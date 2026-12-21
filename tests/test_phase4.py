"""Phase 4 tests - Production, Inventory and Cost Management, their REST API,
pages, dashboard figures, access control and database rules (including
concurrent stock consumption).
Run with:  python -m pytest -v tests/test_phase4.py"""
import re
import threading
from decimal import Decimal

import pymysql
import pytest

from database import db
from modules import costs as cost_module
from modules import inventory as inventory_module
from modules import production as production_module
from modules.catalog_common import CatalogError
from tests.conftest import ADMIN_EMAIL
from tests.test_phase3 import (  # noqa: F401  (maker and rival are fixtures)
    _sign_in,
    create_formulation,
    create_material,
    create_product,
    example_recipe,
    maker,
    rival,
)


# --- Helpers --------------------------------------------------------------------------
def q1(app, sql, params=()):
    with app.app_context():
        return db.query_one(sql, params)


def qall(app, sql, params=()):
    with app.app_context():
        return db.query_all(sql, params)


def stock(app, material):
    return q1(app, "SELECT current_stock FROM raw_materials WHERE id = %s",
              (material["id"],))["current_stock"]


def setup_recipe(client):
    """Premium Interior Emulsion, 100 L reference batch (see Phase 3 tests):
    binder 20 L (800 in stock), water 35 L (5000), TiO2 15 kg (500, min 50),
    CaCO3 20000 g = 20 kg (25 kg in stock), additives 5 L (40)."""
    product, materials, items = example_recipe(client)
    formulation = create_formulation(client, product["id"], items)
    return product, materials, formulation


def new_batch(client, product, formulation, quantity=100, unit="L", status="PLANNED", **extra):
    payload = {"product_id": product["id"], "formulation_id": formulation["id"],
               "planned_quantity": quantity, "unit": unit, "status": status, **extra}
    response = client.post("/api/production/batches", json=payload)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["data"]


def start(client, batch_id, expected=200):
    response = client.post(f"/api/production/batches/{batch_id}/status", json={"status": "IN_PROGRESS"})
    assert response.status_code == expected, response.get_json()
    return response.get_json()


def planned_consumption(batch):
    return [{"raw_material_id": r["raw_material_id"], "actual_quantity": r["planned_quantity"]}
            for r in batch["requirements"]]


def packs_total(packaging):
    """Litres in [{"pack_size": "20 L", "packs": 5}, ...] (100)."""
    total = Decimal("0")
    for p in packaging:
        size, unit = str(p["pack_size"]).split()
        total += Decimal(size) * int(p["packs"]) * (Decimal("0.001") if unit == "ml" else 1)
    return total


def approve_quality(client, batch_id):
    """Run and APPROVE the batch's quality test with values inside every limit
    (adds one mandatory pass/fail parameter when none exists)."""
    url = f"/api/quality/batches/{batch_id}/tests"
    response = client.post(url, json={})
    if response.status_code == 400 and "mandatory" in response.get_json()["error"]["message"]:
        added = client.post("/api/quality/parameters", json={
            "parameter_name": "Batch release check", "parameter_code": "QC-RELEASE", "unit": "",
            "value_type": "PASS_FAIL", "min_value": None, "max_value": None,
            "is_mandatory": True, "status": "ACTIVE"})
        assert added.status_code == 201, added.get_json()
        response = client.post(url, json={})
    assert response.status_code == 201, response.get_json()
    test = response.get_json()["data"]
    results = []
    for r in test["results"]:
        if r["value_type"] == "PASS_FAIL":
            value = "PASS"
        else:
            low, high = r["min_value"], r["max_value"]
            value = ((Decimal(str(low)) + Decimal(str(high))) / 2 if low is not None and high is not None
                     else low if low is not None else high if high is not None else 1)
            value = str(value)
        results.append({"parameter_id": r["parameter_id"], "value": value})
    done = client.post(f"/api/quality/tests/{test['id']}/submit",
                       json={"results": results, "decision": "APPROVE"})
    assert done.status_code == 200 and done.get_json()["data"]["status"] == "PASSED", done.get_json()
    return done.get_json()["data"]


def reject_quality(client, batch_id, remarks="Viscosity out of range"):
    """Run and REJECT the batch's quality test (a pass/fail check recorded as FAIL)."""
    url = f"/api/quality/batches/{batch_id}/tests"
    response = client.post(url, json={})
    if response.status_code == 400 and "mandatory" in response.get_json()["error"]["message"]:
        added = client.post("/api/quality/parameters", json={
            "parameter_name": "Batch release check", "parameter_code": "QC-RELEASE", "unit": "",
            "value_type": "PASS_FAIL", "min_value": None, "max_value": None,
            "is_mandatory": True, "status": "ACTIVE"})
        assert added.status_code == 201, added.get_json()
        response = client.post(url, json={})
    assert response.status_code == 201, response.get_json()
    test = response.get_json()["data"]
    results = []
    for r in test["results"]:
        if r["value_type"] == "PASS_FAIL":
            value = "FAIL"
        else:
            low, high = r["min_value"], r["max_value"]
            value = str(Decimal(str(low)) - 1 if low is not None
                        else Decimal(str(high)) + 1 if high is not None else 1)
        results.append({"parameter_id": r["parameter_id"], "value": value})
    done = client.post(f"/api/quality/tests/{test['id']}/submit",
                       json={"results": results, "decision": "REJECT", "remarks": remarks})
    assert done.status_code == 200 and done.get_json()["data"]["status"] == "FAILED", done.get_json()
    return done.get_json()["data"]


def stock_buckets(client, per_size=1000):
    """Empty buckets for packing (the five bucket materials, +per_size each)."""
    client.get("/manufacturer/packaging")  # creates the bucket materials
    rows = client.get("/api/raw-materials?q=Empty+paint+bucket").get_json()["data"]
    for row in rows:
        if row["category"] == "Packaging":
            response = client.post("/api/inventory/adjustments", json={
                "raw_material_id": row["id"], "direction": "IN", "quantity": per_size,
                "reason": "Empty buckets for packing"})
            assert response.status_code in (200, 201), response.get_json()


def pack_in_buckets(client, batch_id, packaging, expected=302):
    """Pack a quality-approved batch: [{"pack_size": "20 L", "packs": 5}, ...]."""
    data = {"action": "confirm"}
    for p in packaging:
        data[f"buckets_{int(Decimal(str(p['pack_size']).split()[0]))}"] = str(p["packs"])
    response = client.post(f"/manufacturer/packaging/batch/{batch_id}", data=data)
    assert response.status_code == expected, response.get_data(as_text=True)[-2000:]
    return response


def complete(client, batch_id, packaging=None, consumption=None, expected=200, produced=None,
             pack=True):
    """Complete a batch with the quantity produced (the packs' total unless given) and,
    when it succeeds, approve its quality test and pack ``packaging`` in buckets - the
    order the app enforces (Production -> Quality approval -> Packaging)."""
    packaging = packaging or [{"pack_size": "20 L", "packs": 5}]
    body = {"produced_quantity": str(produced if produced is not None else packs_total(packaging))}
    if consumption is not None:
        body["consumption"] = consumption
    response = client.post(f"/api/production/batches/{batch_id}/complete", json=body)
    assert response.status_code == expected, response.get_json()
    if expected != 200 or not pack:
        return response.get_json()
    approve_quality(client, batch_id)
    stock_buckets(client)
    pack_in_buckets(client, batch_id, packaging)
    return client.get(f"/api/production/batches/{batch_id}").get_json()


def run_batch(client, product, formulation, quantity=100, packaging=None, pack=True):
    """Create, start and complete a batch with the planned consumption; then (``pack``)
    approve its quality and pack it, so its paint is saleable stock."""
    batch = new_batch(client, product, formulation, quantity)
    start(client, batch["id"])
    return complete(client, batch["id"], packaging, planned_consumption(batch), pack=pack)["data"]


def movement_count(app, **where):
    sql = "SELECT COUNT(*) AS n FROM inventory_transactions WHERE 1 = 1"
    params = []
    for column, value in where.items():
        sql += f" AND {column} = %s"
        params.append(value)
    return q1(app, sql, params)["n"]


# =========================================================================================
# Production Management
# =========================================================================================
def test_create_batch_calculates_requirements_without_deducting_stock(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    before = {k: stock(app, m) for k, m in materials.items()}
    movements_before = movement_count(app)

    batch = new_batch(client, product, formulation, 200)

    assert re.fullmatch(rf"PB-{maker['id']:03d}-00001", batch["batch_code"])
    assert batch["status"] == "PLANNED" and batch["planned_quantity"] == 200.0
    assert batch["actual_quantity"] is None
    planned = {r["material_code"]: (r["planned_quantity"], r["unit"]) for r in batch["requirements"]}
    # 200 L is twice the 100 L reference batch; CaCO3 (20000 g) is shown in its stock unit.
    assert planned == {"RM-BIND": (40.0, "L"), "RM-H2O": (70.0, "L"), "RM-TIO2": (30.0, "kg"),
                       "RM-CACO3": (40.0, "kg"), "RM-ADD": (10.0, "L")}
    assert {k: stock(app, m) for k, m in materials.items()} == before
    assert movement_count(app) == movements_before
    assert [e["event_type"] for e in batch["history"]] == ["CREATED", "PLANNED"]


def test_requirements_calculation_checks_availability(client, maker):
    product, materials, formulation = setup_recipe(client)
    data = client.get(f"/api/production/requirements?formulation_id={formulation['id']}"
                      "&quantity=200&unit=L").get_json()["data"]
    lines = {l["material_code"]: l for l in data["lines"]}
    assert lines["RM-BIND"]["required_in_stock_unit"] == 40.0 and lines["RM-BIND"]["sufficient"]
    assert lines["RM-CACO3"]["sufficient"] is False and lines["RM-CACO3"]["shortage"] == 15.0
    assert data["all_sufficient"] is False

    # 50 000 ml = 50 L: half the reference batch.
    data = client.get(f"/api/production/requirements?formulation_id={formulation['id']}"
                      "&quantity=50000&unit=ml").get_json()["data"]
    assert {l["material_code"]: l["required_in_stock_unit"] for l in data["lines"]}["RM-TIO2"] == 7.5
    assert data["all_sufficient"] is True

    bad = client.get(f"/api/production/requirements?formulation_id={formulation['id']}&quantity=5&unit=kg")
    assert bad.status_code == 400 and "unit" in bad.get_json()["error"]["fields"]


def test_create_batch_through_the_page_with_preview(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    form = {"product_id": product["id"], "formulation_id": formulation["id"],
            "planned_quantity": "200", "unit": "L", "planned_start_date": "2026-12-20",
            "notes": "Rush order"}

    preview = client.post("/manufacturer/production/new", data={**form, "action": "preview"})
    html = preview.get_data(as_text=True)
    assert preview.status_code == 200
    assert "Required raw materials for 200 L" in html
    assert "Short by 15 kg" in html and "Not enough raw material" in html
    assert q1(app, "SELECT COUNT(*) AS n FROM production_batches")["n"] == 0  # nothing saved

    response = client.post("/manufacturer/production/new", data={**form, "action": "draft"})
    assert response.status_code == 302
    row = q1(app, "SELECT * FROM production_batches")
    assert row["status"] == "DRAFT" and row["notes"] == "Rush order"
    assert str(row["planned_start_date"]) == "2026-12-20"
    html = client.get(response.headers["Location"]).get_data(as_text=True)
    assert row["batch_code"] in html and "Not enough raw material" in html


@pytest.mark.parametrize("change, field", [
    ({"planned_quantity": 0}, "planned_quantity"),
    ({"planned_quantity": -5}, "planned_quantity"),
    ({"planned_quantity": "abc"}, "planned_quantity"),
    ({"unit": "kg"}, "unit"),
    ({"unit": "gallon"}, "unit"),
    ({"product_id": 999999}, "product_id"),
    ({"formulation_id": 999999}, "formulation_id"),
    ({"planned_start_date": "20-12-2026"}, "planned_start_date"),
])
def test_invalid_batch_input_is_rejected(app, client, maker, change, field):
    product, materials, formulation = setup_recipe(client)
    payload = {"product_id": product["id"], "formulation_id": formulation["id"],
               "planned_quantity": 100, "unit": "L"}
    payload.update(change)
    response = client.post("/api/production/batches", json=payload)
    assert response.status_code == 400
    assert field in response.get_json()["error"]["fields"]
    assert q1(app, "SELECT COUNT(*) AS n FROM production_batches")["n"] == 0


def test_batch_must_use_the_products_active_formulation(client, maker):
    product, materials, formulation = setup_recipe(client)
    other = create_product(client, product_code="EXT-1", product_name="Exterior")
    items = [{"raw_material_id": materials["water"]["id"], "quantity": 10, "unit": "L"}]
    other_formulation = create_formulation(client, other["id"], items)

    def post(**change):
        payload = {"product_id": product["id"], "formulation_id": formulation["id"],
                   "planned_quantity": 100, **change}
        return client.post("/api/production/batches", json=payload)

    response = post(formulation_id=other_formulation["id"])
    assert response.status_code == 400
    assert "different product" in response.get_json()["error"]["fields"]["formulation_id"]

    client.patch(f"/api/formulations/{formulation['id']}/status", json={"status": "INACTIVE"})
    response = post()
    assert response.status_code == 400
    assert "active formulation" in response.get_json()["error"]["fields"]["formulation_id"]

    # Unit defaults to the product's unit.
    client.patch(f"/api/formulations/{formulation['id']}/status", json={"status": "ACTIVE"})
    assert post().get_json()["data"]["unit"] == "L"


def test_unique_batch_ids(app, client, maker, rival):
    product, materials, formulation = setup_recipe(client)
    codes = [new_batch(client, product, formulation)["batch_code"] for _ in range(3)]
    assert codes == [f"PB-{maker['id']:03d}-0000{n}" for n in (1, 2, 3)]

    rival_client, rival_user = rival
    rival_product, _, rival_formulation = setup_recipe(rival_client)
    rival_code = new_batch(rival_client, rival_product, rival_formulation)["batch_code"]
    assert rival_code == f"PB-{rival_user['id']:03d}-00001" and rival_code not in codes

    with app.app_context():
        row = db.query_one("SELECT * FROM production_batches WHERE batch_code = %s", (codes[0],))
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute(
                "INSERT INTO production_batches (manufacturer_id, batch_number, batch_code, product_id, "
                "formulation_id, planned_quantity, unit) VALUES (%s, 99, %s, %s, %s, 1, 'L')",
                (maker["id"], codes[0], row["product_id"], row["formulation_id"]),
            )


def test_start_is_rejected_when_stock_is_insufficient(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, 200)  # needs 40 kg CaCO3, 25 in stock

    error = start(client, batch["id"], expected=409)["error"]["message"]
    assert "Calcium Carbonate" in error and "40 kg needed" in error and "25 kg available" in error
    assert client.get(f"/api/production/batches/{batch['id']}").get_json()["data"]["status"] == "PLANNED"
    assert stock(app, materials["caco3"]) == Decimal("25.000")


def test_start_counts_stock_committed_to_other_batches(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    first = new_batch(client, product, formulation)   # 20 kg CaCO3
    second = new_batch(client, product, formulation)  # another 20 kg; only 25 kg exist
    start(client, first["id"])

    error = start(client, second["id"], expected=409)["error"]["message"]
    assert "Calcium Carbonate: 20 kg needed, 5 kg available" in error
    assert stock(app, materials["caco3"]) == Decimal("25.000")  # starting deducts nothing

    inventory = {m["material_code"]: m for m in
                 client.get("/api/inventory/raw-materials").get_json()["data"]}
    assert inventory["RM-CACO3"]["committed"] == 20.0 and inventory["RM-CACO3"]["free"] == 5.0

    client.post(f"/api/production/batches/{first['id']}/status",
                json={"status": "CANCELLED", "reason": "Mixer breakdown"})
    start(client, second["id"])  # the cancelled batch no longer holds the stock


def test_full_production_workflow(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])

    response = client.patch(f"/api/production/batches/{batch['id']}/progress",
                            json={"progress": 50, "note": "Dispersion done"})
    assert response.status_code == 200 and response.get_json()["data"]["progress_percent"] == 50

    actual = planned_consumption(batch)
    tio2 = next(i for i in actual if i["raw_material_id"] == materials["tio2"]["id"])
    tio2["actual_quantity"] = 16.25  # used more than planned
    response = client.put(f"/api/production/batches/{batch['id']}/consumption", json={"items": actual})
    assert response.status_code == 200
    assert stock(app, materials["tio2"]) == Decimal("500.000")  # recording does not deduct

    data = complete(client, batch["id"], [{"pack_size": "20 L", "packs": 4},
                                          {"pack_size": "10 L", "packs": 2}])["data"]
    assert data["status"] == "COMPLETED" and data["actual_quantity"] == 100.0
    assert data["progress_percent"] == 100 and data["completed_by"] == maker["id"]

    # Raw materials: deducted by the actual consumption.
    assert stock(app, materials["tio2"]) == Decimal("483.750")
    assert stock(app, materials["binder"]) == Decimal("780.000")
    assert stock(app, materials["caco3"]) == Decimal("5.000")
    # Finished goods: one lot per pack size.
    lots = {l["pack_size"]: l for l in data["finished_goods"]}
    assert lots["20 L"]["quantity_produced"] == 4 and lots["20 L"]["quantity_available"] == 4
    assert lots["10 L"]["quantity_available"] == 2
    # History: every step, with the user.
    assert [e["event_type"] for e in data["history"]] == [
        "CREATED", "PLANNED", "STARTED", "PROGRESS", "CONSUMPTION_RECORDED", "COMPLETED"]
    assert all(e["performed_by"] == maker["id"] for e in data["history"])
    rows = qall(app, "SELECT * FROM inventory_transactions WHERE batch_id = %s "
                     "AND movement_type = 'PRODUCTION_CONSUMPTION'", (batch["id"],))
    assert len(rows) == 5 and all(r["performed_by"] == maker["id"] and r["created_at"] for r in rows)
    assert {r["raw_material_id"]: r["quantity_change"] for r in rows}[materials["tio2"]["id"]] == Decimal("-16.250")


def test_duplicate_completion_is_prevented(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    complete(client, batch["id"], consumption=planned_consumption(batch))
    after_first = {k: stock(app, m) for k, m in materials.items()}
    movements = movement_count(app)

    error = complete(client, batch["id"], consumption=planned_consumption(batch), expected=409)
    assert "already been completed" in error["error"]["message"]
    assert {k: stock(app, m) for k, m in materials.items()} == after_first
    assert movement_count(app) == movements
    assert q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory")["n"] == 1

    # The database itself refuses a second deduction of a material for a batch.
    with app.app_context(), pytest.raises(pymysql.err.IntegrityError):
        db.execute(
            "INSERT INTO inventory_transactions (manufacturer_id, item_type, raw_material_id, "
            "movement_type, quantity_change, balance_after, unit, batch_id) "
            "VALUES (%s, 'RAW_MATERIAL', %s, 'PRODUCTION_CONSUMPTION', -1, 1, 'kg', %s)",
            (maker["id"], materials["tio2"]["id"], batch["id"]),
        )


def test_completion_rules(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    assert "Start production first" in complete(client, batch["id"], expected=409)["error"]["message"]
    start(client, batch["id"])

    # Consumption must be recorded first.
    error = complete(client, batch["id"], expected=400)["error"]
    assert error["fields"] == {"consumption": error["message"]}
    consumption = planned_consumption(batch)
    url = f"/api/production/batches/{batch['id']}/complete"
    # Nothing can be packed at completion: paint is packed only after quality approval.
    for extra in ({"packaging": [{"pack_size": "20 L", "packs": 5}]}, {"buckets": {"20": 5}}):
        response = client.post(url, json={"produced_quantity": 100, "consumption": consumption,
                                          **extra})
        assert response.status_code == 409, extra
        assert "only after the batch passes quality testing" in response.get_json()["error"]["message"]
    # The total quantity produced is required and must be above zero.
    for produced, message in ((None, "Enter the total quantity produced"),
                              ("abc", "Quantity produced"), (0, "Quantity produced"),
                              (-5, "Quantity produced")):
        body = {"consumption": consumption}
        if produced is not None:
            body["produced_quantity"] = produced
        response = client.post(url, json=body)
        assert response.status_code == 400, produced
        assert message in response.get_json()["error"]["message"], produced
    bad = [{**consumption[0], "actual_quantity": -1}] + consumption[1:]
    response = client.post(f"/api/production/batches/{batch['id']}/complete",
                           json={"produced_quantity": 100, "consumption": bad})
    assert response.status_code == 400

    # Nothing was deducted by the refused attempts.
    assert stock(app, materials["tio2"]) == Decimal("500.000")
    assert q1(app, "SELECT status FROM production_batches")["status"] == "IN_PROGRESS"


def test_partially_completed_batch(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    data = complete(client, batch["id"], [{"pack_size": "20 L", "packs": 3}],
                    planned_consumption(batch))["data"]
    assert data["actual_quantity"] == 60.0 and data["yield_percent"] == 60.0 and data["partial"]
    assert stock(app, materials["tio2"]) == Decimal("485.000")  # actual use is still deducted
    html = client.get(f"/manufacturer/production/{batch['id']}").get_data(as_text=True)
    assert "60% of plan (partial)" in html


def test_cancel_batch_without_using_materials(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    url = f"/api/production/batches/{batch['id']}/status"
    response = client.post(url, json={"status": "CANCELLED"})
    assert response.status_code == 400 and "reason" in response.get_json()["error"]["fields"]

    response = client.post(url, json={"status": "CANCELLED", "reason": "Order withdrawn"})
    assert response.status_code == 200
    assert response.get_json()["data"]["cancel_reason"] == "Order withdrawn"
    assert client.post(url, json={"status": "CANCELLED", "reason": "again"}).status_code == 409
    assert client.post(url, json={"status": "IN_PROGRESS"}).status_code == 409
    assert stock(app, materials["tio2"]) == Decimal("500.000")
    assert q1(app, "SELECT COUNT(*) AS n FROM production_costs")["n"] == 0

    done = run_batch(client, product, formulation)
    response = client.post(f"/api/production/batches/{done['id']}/status",
                           json={"status": "CANCELLED", "reason": "x"})
    assert response.status_code == 409 and "completed batch cannot" in response.get_json()["error"]["message"]


def test_cancel_failed_batch_writes_off_the_materials_used(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    url = f"/api/production/batches/{batch['id']}/status"

    # Nothing recorded yet: nothing to write off.
    response = client.post(url, json={"status": "CANCELLED", "reason": "Gelled", "write_off": True})
    assert response.status_code == 400

    client.put(f"/api/production/batches/{batch['id']}/consumption", json={"items": [
        {"raw_material_id": materials["binder"]["id"], "actual_quantity": 12},
        {"raw_material_id": materials["tio2"]["id"], "actual_quantity": 9},
    ]})
    response = client.post(url, json={"status": "CANCELLED", "reason": "Gelled", "write_off": True})
    assert response.status_code == 200
    assert stock(app, materials["binder"]) == Decimal("788.000")
    assert stock(app, materials["tio2"]) == Decimal("491.000")
    assert stock(app, materials["water"]) == Decimal("5000.000")  # not used, not deducted
    assert q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory")["n"] == 0
    cost = q1(app, "SELECT * FROM production_costs WHERE batch_id = %s", (batch["id"],))
    assert cost["raw_material_cost"] == Decimal("12") * 310 + Decimal("9") * 310
    assert cost["quantity"] == 0 and cost["cost_per_unit"] is None


def test_edit_only_draft_or_planned_batches(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    payload = {"product_id": product["id"], "formulation_id": formulation["id"],
               "planned_quantity": 50, "unit": "L"}
    data = client.put(f"/api/production/batches/{batch['id']}", json=payload).get_json()["data"]
    assert {r["material_code"]: r["planned_quantity"] for r in data["requirements"]}["RM-CACO3"] == 10.0

    start(client, batch["id"])
    assert client.put(f"/api/production/batches/{batch['id']}", json=payload).status_code == 409
    assert client.get(f"/manufacturer/production/{batch['id']}/edit").status_code == 302


def test_production_workflow_through_the_pages(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, status="DRAFT")
    base = f"/manufacturer/production/{batch['id']}"

    assert client.post(f"{base}/plan").status_code == 302
    assert client.post(f"{base}/start").status_code == 302
    assert client.post(f"{base}/progress", data={"progress": "40", "note": "Milling"}).status_code == 302
    lines = batch["requirements"]
    form = {f"actual_{l['raw_material_id']}": str(l["planned_quantity"]) for l in lines}
    client.post(f"{base}/consumption", data={**form, "action": "save"})
    assert stock(app, materials["tio2"]) == Decimal("500.000")

    # Packs posted with the completion are refused: packing comes after quality approval.
    html = client.post(f"{base}/consumption", data={
        **form, "action": "complete", "produced_quantity": "100",
        "pack_size": ["1 L", "4 L", "10 L", "20 L"], "pack_count": ["", "0", "", "5"],
    }, follow_redirects=True).get_data(as_text=True)
    assert "only after the batch passes quality testing" in html
    assert stock(app, materials["tio2"]) == Decimal("500.000")

    response = client.post(f"{base}/consumption", data={
        **form, "action": "complete", "note": "Good batch", "produced_quantity": "100",
    }, follow_redirects=True)
    html = response.get_data(as_text=True)
    assert "has been completed" in html and "Pending Quality Test" in html
    assert stock(app, materials["tio2"]) == Decimal("485.000")
    # Nothing is packed or saleable until the quality test is approved.
    assert q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory")["n"] == 0
    assert q1(app, "SELECT actual_quantity FROM production_batches WHERE id = %s",
              (batch["id"],))["actual_quantity"] == Decimal("100.000")

    # A repeated form submission is refused with a message, not a second deduction.
    html = client.post(f"{base}/consumption", data={**form, "action": "complete",
                                                    "produced_quantity": "100"},
                       follow_redirects=True).get_data(as_text=True)
    assert "already been completed" in html
    assert stock(app, materials["tio2"]) == Decimal("485.000")


def test_production_history_lists_and_filters(client, maker):
    product, materials, formulation = setup_recipe(client)
    done = run_batch(client, product, formulation)
    planned = new_batch(client, product, formulation, 10)

    history = client.get("/api/production/history").get_json()["data"]
    assert [b["batch_code"] for b in history] == [done["batch_code"]]
    listed = client.get("/api/production/batches?status=PLANNED").get_json()["data"]
    assert [b["id"] for b in listed] == [planned["id"]]
    html = client.get("/manufacturer/production?status=COMPLETED").get_data(as_text=True)
    assert done["batch_code"] in html and planned["batch_code"] not in html
    html = client.get(f"/manufacturer/production?q={planned['batch_code']}").get_data(as_text=True)
    assert planned["batch_code"] in html and done["batch_code"] not in html


# =========================================================================================
# Inventory Management
# =========================================================================================
def test_raw_material_inventory_shows_consumed_and_remaining(client, maker):
    product, materials, formulation = setup_recipe(client)
    run_batch(client, product, formulation)
    rows = {m["material_code"]: m for m in client.get("/api/inventory/raw-materials").get_json()["data"]}
    assert rows["RM-TIO2"]["consumed"] == 15.0 and rows["RM-TIO2"]["current_stock"] == 485.0
    assert rows["RM-TIO2"]["opening_stock"] == 500.0
    assert rows["RM-CACO3"]["consumed"] == 20.0 and rows["RM-CACO3"]["current_stock"] == 5.0
    html = client.get("/manufacturer/inventory/raw-materials").get_data(as_text=True)
    assert "Titanium Dioxide" in html and "485 kg" in html


def test_stock_adjustments(app, client, maker):
    material = create_material(client)  # 500 kg
    url = "/api/inventory/adjustments"

    response = client.post(url, json={"raw_material_id": material["id"], "direction": "IN",
                                      "quantity": 12.5, "reason": "Delivery GRN-104"})
    assert response.status_code == 201 and response.get_json()["data"]["balance"] == 512.5
    move = response.get_json()["data"]["movement"]
    assert move["movement_type"] == "ADJUSTMENT_IN" and move["reason"] == "Delivery GRN-104"
    assert move["balance_after"] == 512.5 and move["performed_by_name"] == "Asha Rao"

    response = client.post(url, json={"raw_material_id": material["id"], "direction": "OUT",
                                      "quantity": 600, "reason": "Count"})
    assert response.status_code == 409 and "cannot become negative" in response.get_json()["error"]["message"]
    assert stock(app, material) == Decimal("512.500")

    for body, field in (
        ({"direction": "OUT", "quantity": 1}, "reason"),
        ({"direction": "OUT", "quantity": 0, "reason": "x"}, "quantity"),
        ({"direction": "OUT", "quantity": -3, "reason": "x"}, "quantity"),
        ({"direction": "SIDEWAYS", "quantity": 1, "reason": "x"}, "direction"),
    ):
        response = client.post(url, json={"raw_material_id": material["id"], **body})
        assert response.status_code == 400 and field in response.get_json()["error"]["fields"], body
    assert client.post(url, json={"raw_material_id": 999999, "direction": "IN", "quantity": 1,
                                  "reason": "x"}).status_code == 404

    page = client.post(f"/manufacturer/inventory/raw-materials/{material['id']}/adjust",
                       data={"direction": "OUT", "quantity": "2.5", "reason": "Damaged bag"})
    assert page.status_code == 302
    assert stock(app, material) == Decimal("510.000")
    page = client.post(f"/manufacturer/inventory/raw-materials/{material['id']}/adjust",
                       data={"direction": "OUT", "quantity": "9999", "reason": "x"})
    assert page.status_code == 400 and "cannot become negative" in page.get_data(as_text=True)


def test_negative_inventory_is_impossible(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    done = run_batch(client, product, formulation)
    with app.app_context():
        with pytest.raises(pymysql.err.MySQLError):
            db.execute("UPDATE raw_materials SET current_stock = current_stock - 1000 WHERE id = %s",
                       (materials["caco3"]["id"],))
        with pytest.raises(pymysql.err.MySQLError):  # available would drop below zero
            db.execute("UPDATE finished_goods_inventory SET quantity_available = quantity_available - 6, "
                       "quantity_dispatched = quantity_dispatched + 6 WHERE batch_id = %s", (done["id"],))
    with app.test_request_context():
        material = inventory_module.lock_materials(maker["id"], [materials["caco3"]["id"]])[materials["caco3"]["id"]]
        with pytest.raises(CatalogError):
            inventory_module.change_material_stock(maker["id"], maker["id"], material, Decimal("-6"),
                                                   "ADJUSTMENT_OUT", reason="x")
    assert stock(app, materials["caco3"]) == Decimal("5.000")


def test_stock_movement_history_is_complete(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    tio2 = materials["tio2"]
    client.put(f"/api/raw-materials/{tio2['id']}", json={
        **{k: tio2[k] for k in ("material_name", "material_code", "category", "unit", "opening_stock",
                                "minimum_stock", "unit_price", "supplier_name", "status")},
        "current_stock": 520})  # edited on the Phase 3 form: +20
    client.post("/api/inventory/adjustments", json={"raw_material_id": tio2["id"], "direction": "OUT",
                                                    "quantity": 4, "reason": "Spill"})
    done = run_batch(client, product, formulation)

    data = client.get(f"/api/inventory/movements?material_id={tio2['id']}").get_json()["data"]
    types = [m["movement_type"] for m in reversed(data["movements"])]
    assert types == ["OPENING", "STOCK_EDIT", "ADJUSTMENT_OUT", "PRODUCTION_CONSUMPTION"]
    assert [m["balance_after"] for m in reversed(data["movements"])] == [500.0, 520.0, 516.0, 501.0]
    assert all(m["performed_by_name"] == "Asha Rao" for m in data["movements"])

    # For every material: the movements add up to the current stock.
    for material in materials.values():
        total = q1(app, "SELECT COALESCE(SUM(quantity_change), 0) AS s FROM inventory_transactions "
                        "WHERE raw_material_id = %s", (material["id"],))["s"]
        assert total == stock(app, material), material["material_code"]

    by_batch = client.get(f"/api/inventory/movements?batch_id={done['id']}").get_json()["data"]
    assert by_batch["total"] == 6  # 5 materials consumed + 1 finished goods lot
    by_type = client.get("/api/inventory/movements?type=PRODUCTION_OUTPUT").get_json()["data"]
    assert by_type["total"] == 1 and by_type["movements"][0]["unit"] == "packs"
    html = client.get(f"/manufacturer/inventory/movements?batch_id={done['id']}").get_data(as_text=True)
    assert "Used in production" in html and done["batch_code"] in html


def test_finished_goods_and_batch_wise_inventory(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    first = run_batch(client, product, formulation, 100,
                      [{"pack_size": "20 L", "packs": 3}, {"pack_size": "4 L", "packs": 10}])
    client.post("/api/inventory/adjustments", json={"raw_material_id": materials["caco3"]["id"],
                                                    "direction": "IN", "quantity": 20, "reason": "Delivery"})
    second = run_batch(client, product, formulation, 100, [{"pack_size": "20 L", "packs": 5}])

    summary = {g["pack_size"]: g for g in client.get("/api/inventory/finished-goods").get_json()["data"]}
    assert summary["20 L"]["available"] == 8 and summary["20 L"]["lots"] == 2
    assert summary["20 L"]["available_volume"] == 160.0
    assert summary["4 L"]["produced"] == 10
    lots = client.get("/api/inventory/finished-goods?view=lots").get_json()["data"]
    assert len(lots) == 3 and all(l["manufactured_at"] for l in lots)

    batch_view = client.get(f"/api/inventory/batches/{first['id']}").get_json()["data"]
    assert sorted(l["pack_size"] for l in batch_view["finished_goods"]) == ["20 L", "4 L"]
    assert len(batch_view["movements"]) == 7
    html = client.get("/manufacturer/inventory/finished-goods").get_data(as_text=True)
    assert first["batch_code"] in html and second["batch_code"] in html

    stats = client.get("/api/dashboard/stats").get_json()["data"]["inventory"]
    assert stats["finished_goods_packs"] == 18
    assert stats["finished_goods_stock"] == [{"unit": "L", "quantity": 200.0}]


def test_reservation_and_dispatch_keep_finished_goods_consistent(app, client, maker):
    """100 buckets produced; 20 reserved and dispatched -> 80 available (Phase 6 hooks)."""
    product = create_product(client, product_code="BKT", packaging_sizes="20 L")
    water = create_material(client, material_code="W", unit="L", opening_stock="5000")
    formulation = create_formulation(client, product["id"], [
        {"raw_material_id": water["id"], "quantity": 100, "unit": "L"}])
    done = run_batch(client, product, formulation, 2000, [{"pack_size": "20 L", "packs": 100}])
    lot_id = done["finished_goods"][0]["id"]

    with app.test_request_context():
        lot = inventory_module.reserve_finished_goods(maker["id"], maker["id"], lot_id, 20, "Order 1")
        assert (lot["quantity_available"], lot["quantity_reserved"]) == (80, 20)
        lot = inventory_module.dispatch_finished_goods(maker["id"], maker["id"], lot_id, 20, "Order 1")
        assert (lot["quantity_available"], lot["quantity_reserved"], lot["quantity_dispatched"]) == (80, 0, 20)
        with pytest.raises(CatalogError):
            inventory_module.dispatch_finished_goods(maker["id"], maker["id"], lot_id, 1)  # none reserved
        with pytest.raises(CatalogError):
            inventory_module.reserve_finished_goods(maker["id"], maker["id"], lot_id, 81)
        inventory_module.reserve_finished_goods(maker["id"], maker["id"], lot_id, 5)
        lot = inventory_module.release_reservation(maker["id"], maker["id"], lot_id, 5)
        assert lot["quantity_available"] == 80 and lot["quantity_produced"] == 100
    types = [m["movement_type"] for m in reversed(client.get(
        f"/api/inventory/movements?item_type=FINISHED_GOOD").get_json()["data"]["movements"])]
    assert types == ["PRODUCTION_OUTPUT", "RESERVATION", "DISPATCH", "RESERVATION", "RESERVATION_RELEASE"]


def test_low_stock_is_flagged_after_production(client, maker):
    product, materials, formulation = setup_recipe(client)
    client.put(f"/api/raw-materials/{materials['caco3']['id']}", json={
        **{k: materials["caco3"][k] for k in ("material_name", "material_code", "category", "unit",
                                               "opening_stock", "unit_price", "supplier_name", "status")},
        "current_stock": 25, "minimum_stock": 10})
    assert client.get("/api/inventory/low-stock").get_json()["data"] == []
    run_batch(client, product, formulation)  # leaves 5 kg
    low = client.get("/api/inventory/low-stock").get_json()["data"]
    assert [m["material_code"] for m in low] == ["RM-CACO3"]
    assert client.get("/api/dashboard/stats").get_json()["data"]["low_stock_materials"] == 1


# =========================================================================================
# Cost Management
# =========================================================================================
def _set_prices(app, materials, prices):
    with app.app_context():
        for key, price in prices.items():
            db.execute("UPDATE raw_materials SET unit_price = %s WHERE id = %s",
                       (price, materials[key]["id"]))


EXAMPLE_PRICES = {"binder": 100, "water": 0, "tio2": 300, "caco3": 50, "additive": 100}
# 20 L x 100 + 35 L x 0 + 15 kg x 300 + 20 kg x 50 + 5 L x 100 = 8,000
EXAMPLE_EXPENSES = {"LABOUR": 1500, "ELECTRICITY": 1000, "WATER": 500}


def _example_batch(app, client):
    """The example recipe at prices that make its raw material cost ₹8,000."""
    product, materials, formulation = setup_recipe(client)
    _set_prices(app, materials, EXAMPLE_PRICES)
    return product, materials, formulation


def test_raw_material_cost_uses_actual_consumption_and_purchase_price(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    _set_prices(app, materials, {"binder": "120.50", "tio2": "310.25"})
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    actual = planned_consumption(batch)
    for item in actual:
        if item["raw_material_id"] == materials["binder"]["id"]:
            item["actual_quantity"] = 21.333
    data = complete(client, batch["id"], consumption=actual)["data"]

    lines = {m["material_code"]: m for m in data["cost"]["materials"]}
    assert lines["RM-BIND"]["material_cost"] == 2570.63  # 21.333 L x 120.50 = 2570.6265
    assert lines["RM-TIO2"]["material_cost"] == 4653.75  # 15 kg x 310.25
    rows = qall(app, "SELECT actual_quantity, unit_price, material_cost FROM production_consumption "
                     "WHERE batch_id = %s", (batch["id"],))
    assert sum(r["material_cost"] for r in rows) == Decimal(str(data["cost"]["raw_material_cost"]))
    assert all(r["material_cost"] == (r["actual_quantity"] * r["unit_price"]).quantize(Decimal("0.01"))
               for r in rows)


def _earlier_expense(app, batch_id, category, amount):
    """An expense a batch already had before expenses moved to Operating Expenses
    (they can no longer be entered per batch)."""
    from modules import costs
    with app.app_context():
        db.execute("INSERT INTO production_expenses (batch_id, manufacturer_id, category, amount) "
                   "SELECT id, manufacturer_id, %s, %s FROM production_batches WHERE id = %s",
                   (category, amount, batch_id))
        row = db.query_one("SELECT manufacturer_id, status FROM production_batches WHERE id = %s",
                           (batch_id,))
        if row["status"] in ("COMPLETED", "CANCELLED"):
            costs.save_cost_record(row["manufacturer_id"], batch_id)


def test_total_and_unit_production_cost(app, client, maker):
    """100 buckets: raw materials 8,000 + earlier batch expenses 3,000 = 11,000; 110 each."""
    product, materials, formulation = _example_batch(app, client)
    batch = new_batch(client, product, formulation)
    for category, amount in EXAMPLE_EXPENSES.items():
        _earlier_expense(app, batch["id"], category, amount)
    estimate = client.get(f"/api/costs/batches/{batch['id']}").get_json()["data"]
    assert estimate["estimate"] is True and estimate["total_cost"] == 11000.0

    start(client, batch["id"])
    complete(client, batch["id"], [{"pack_size": "1 L", "packs": 100}], planned_consumption(batch))
    sheet = client.get(f"/api/costs/batches/{batch['id']}").get_json()["data"]
    assert sheet["estimate"] is False
    assert sheet["raw_material_cost"] == 8000.0
    assert sheet["expenses"] == {"labour": 1500.0, "electricity": 1000.0, "water": 500.0,
                                 "machinery": 0.0, "packaging": 0.0, "other": 0.0}
    assert sheet["total_cost"] == 11000.0
    assert sheet["quantity"] == 100.0 and sheet["cost_per_unit"] == 110.0
    assert sheet["packs"][0]["cost_per_pack"] == 110.0

    record = q1(app, "SELECT * FROM production_costs WHERE batch_id = %s", (batch["id"],))
    assert record["total_cost"] == Decimal("11000.00") and record["cost_per_unit"] == Decimal("110.0000")
    html = client.get(f"/manufacturer/costs/batches/{batch['id']}").get_data(as_text=True)
    assert "₹11,000.00" in html and "₹110.00" in html and "Earlier batch expenses" in html


@pytest.mark.parametrize("category", ["LABOUR", "ELECTRICITY", "WATER", "MACHINERY", "OTHER"])
def test_expenses_are_no_longer_entered_per_batch(app, client, maker, category):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    response = client.post(f"/api/costs/batches/{batch['id']}/expenses",
                           json={"category": category, "amount": 10})
    assert response.status_code == 400 and "category" in response.get_json()["error"]["fields"]
    assert client.post(f"/manufacturer/costs/batches/{batch['id']}",
                       data={"category": category, "amount": "10"}).status_code == 405
    assert q1(app, "SELECT COUNT(*) AS n FROM production_expenses")["n"] == 0
    html = client.get(f"/manufacturer/costs/batches/{batch['id']}").get_data(as_text=True)
    for gone in ("Add a charge", "Labour charges</option>", 'name="category"'):
        assert gone not in html, gone
    assert "Operating Expenses" in html


def test_historical_cost_records(app, client, maker):
    product, materials, formulation = _example_batch(app, client)
    first = run_batch(client, product, formulation, 100, [{"pack_size": "20 L", "packs": 5}])
    assert first["cost"]["total_cost"] == 8000.0

    # Later price changes do not rewrite history.
    _set_prices(app, materials, {"tio2": 999})
    sheet = client.get(f"/api/costs/batches/{first['id']}").get_json()["data"]
    assert sheet["raw_material_cost"] == 8000.0

    # An earlier batch expense stays in the record; removing it restores it.
    _earlier_expense(app, first["id"], "ELECTRICITY", 750)
    assert q1(app, "SELECT total_cost FROM production_costs WHERE batch_id = %s",
              (first["id"],))["total_cost"] == Decimal("8750.00")
    expense_id = q1(app, "SELECT id FROM production_expenses")["id"]
    assert client.delete(f"/api/costs/expenses/{expense_id}").status_code == 200
    assert q1(app, "SELECT total_cost FROM production_costs WHERE batch_id = %s",
              (first["id"],))["total_cost"] == Decimal("8000.00")

    client.post("/api/inventory/adjustments", json={"raw_material_id": materials["caco3"]["id"],
                                                    "direction": "IN", "quantity": 20, "reason": "Delivery"})
    second = run_batch(client, product, formulation, 50, [{"pack_size": "1 L", "packs": 50}])
    report = client.get("/api/costs/reports").get_json()["data"]
    assert report["totals"]["batches"] == 2
    tio2_second = 7.5 * 999
    assert report["totals"]["total_cost"] == pytest.approx(8000 + 1000 + 500 + 250 + tio2_second)
    by_product = report["by_product"][0]
    assert by_product["batches"] == 2 and by_product["quantity"] == 150.0
    assert len(report["monthly"]) == 1
    batches = client.get("/api/costs/batches?status=COMPLETED").get_json()["data"]
    assert {b["id"] for b in batches} == {first["id"], second["id"]}

    html = client.get("/manufacturer/costs/reports").get_data(as_text=True)
    assert "By product" in html and "By month" in html
    assert client.get("/manufacturer/costs/reports?from=2026-12-31&to=2026-01-01").status_code == 400


def test_cost_pages_and_dashboard_cost_figures(app, client, maker):
    product, materials, formulation = _example_batch(app, client)
    run_batch(client, product, formulation, 100, [{"pack_size": "20 L", "packs": 5}])
    stats = client.get("/api/dashboard/stats").get_json()["data"]
    assert stats["costs"]["total_production_cost"] == 8000.0
    # Cost figures left the dashboard; the cost pages still show them.
    assert "₹8,000.00" in client.get("/manufacturer/costs/reports").get_data(as_text=True)


# =========================================================================================
# Dashboard
# =========================================================================================
def test_dashboard_shows_production_figures_and_charts(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    run_batch(client, product, formulation)
    ongoing = new_batch(client, product, formulation, 10)
    start(client, ongoing["id"])
    new_batch(client, product, formulation, 10)

    html = client.get("/dashboard/manufacturer").get_data(as_text=True)

    def tile(label):
        return html.split(label)[1].split('<span class="cw-tile-value">')[1].split("<")[0]

    assert tile("Batches in progress") == "1"
    assert "1 completed in total" in html
    assert tile("Finished paint stock") == "5"
    # The charts left the dashboard (Reports has them); their API still answers.
    assert "chart.umd.min.js" not in html and "data-chart-values" not in html
    stock = client.get("/api/dashboard/stats").get_json()["data"]["inventory"]
    # kg and L are never added together.
    # (Empty buckets for packing are counted separately, in pieces.)
    assert [r for r in stock["raw_material_stock"] if r["unit"] != "pcs"] == [
        {"unit": "kg", "quantity": 490.0}, {"unit": "L", "quantity": 5780.0}]

    charts = client.get("/api/dashboard/charts").get_json()["data"]
    assert charts["monthly"]["values"][-1] == 1
    assert charts["products"]["labels"] == ["Premium Interior Emulsion (L)"]
    assert charts["products"]["values"] == [100.0]
    assert dict(zip(charts["materials"]["labels"], charts["materials"]["values"]))[
        "Titanium Dioxide (kg)"] == 15.0
    assert charts["inventory"]["values"] == [5]


def test_phase4_pages_render_with_empty_states(client, maker):
    for path, text in (
        ("/manufacturer/production", "No production batches have been created yet."),
        ("/manufacturer/production/new", "Add an active product with an active formulation first."),
        ("/manufacturer/inventory/raw-materials", "You have not added any raw materials yet."),
        ("/manufacturer/inventory/finished-goods", "No finished goods yet."),
        ("/manufacturer/inventory/movements", "No stock movements recorded"),
        ("/manufacturer/costs", "No production batches yet."),
        ("/manufacturer/costs/reports", "No completed batches"),
    ):
        page = client.get(path)
        assert page.status_code == 200, path
        assert text in page.get_data(as_text=True), path
    # Inventory opens on its first tab.
    response = client.get("/manufacturer/inventory")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/manufacturer/inventory/raw-materials")
    html = client.get("/dashboard/manufacturer").get_data(as_text=True)
    for path in ("/manufacturer/production", "/manufacturer/inventory"):
        assert f'href="{path}"' in html
    # Production & Cost: the batch cost pages are its second sub-link.
    assert 'href="/manufacturer/costs"' in client.get("/manufacturer/production").get_data(
        as_text=True)
    assert client.get("/manufacturer/costs").status_code == 200


# =========================================================================================
# Security
# =========================================================================================
PROTECTED_API = [
    ("GET", "/api/production/batches"), ("POST", "/api/production/batches"),
    ("GET", "/api/production/batches/1"), ("POST", "/api/production/batches/1/complete"),
    ("POST", "/api/production/batches/1/status"), ("GET", "/api/production/history"),
    ("GET", "/api/inventory/raw-materials"), ("GET", "/api/inventory/finished-goods"),
    ("GET", "/api/inventory/movements"), ("POST", "/api/inventory/adjustments"),
    ("GET", "/api/costs/batches"), ("POST", "/api/costs/batches/1/expenses"),
    ("GET", "/api/costs/reports"), ("GET", "/api/dashboard/charts"),
]
PROTECTED_PAGES = ["/manufacturer/production", "/manufacturer/production/new",
                   "/manufacturer/inventory", "/manufacturer/inventory/movements",
                   "/manufacturer/costs", "/manufacturer/costs/reports"]


@pytest.mark.parametrize("method, path", PROTECTED_API)
def test_unauthenticated_api_requests_get_401(client, method, path):
    response = client.open(path, method=method, json={})
    assert response.status_code == 401 and response.get_json()["success"] is False


@pytest.mark.parametrize("path", PROTECTED_PAGES)
def test_unauthenticated_pages_redirect_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_dealer_cannot_use_production_apis(app, client, actions, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    dealer = app.test_client()
    _sign_in(actions, "DEALER", "dealer@example.com", client=dealer)
    for method, path in PROTECTED_API:
        path = path.replace("/1", f"/{batch['id']}")
        assert dealer.open(path, method=method, json={}).status_code == 403, path
    for path in PROTECTED_PAGES:
        assert dealer.get(path).status_code == 403, path


def test_distributor_cannot_modify_manufacturer_inventory(app, client, actions, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    distributor = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "dist@example.com", client=distributor)

    attempts = [
        distributor.post("/api/inventory/adjustments", json={
            "raw_material_id": materials["tio2"]["id"], "direction": "OUT", "quantity": 100, "reason": "x"}),
        distributor.post(f"/api/production/batches/{batch['id']}/complete", json={
            "packaging": [{"pack_size": "20 L", "packs": 5}], "consumption": planned_consumption(batch)}),
        distributor.post(f"/manufacturer/inventory/raw-materials/{materials['tio2']['id']}/adjust",
                         data={"direction": "OUT", "quantity": "100", "reason": "x"}),
        distributor.post(f"/manufacturer/production/{batch['id']}/cancel", data={"reason": "x"}),
    ]
    assert [r.status_code for r in attempts] == [403, 403, 403, 403]
    assert stock(app, materials["tio2"]) == Decimal("500.000")
    assert q1(app, "SELECT status FROM production_batches")["status"] == "IN_PROGRESS"


def test_manufacturer_cannot_access_another_manufacturers_batches(app, client, maker, rival):
    rival_client, rival_user = rival
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    url = f"/api/production/batches/{batch['id']}"

    assert rival_client.get(url).status_code == 404
    assert rival_client.post(f"{url}/complete", json={"packaging": []}).status_code == 404
    assert rival_client.post(f"{url}/status", json={"status": "CANCELLED", "reason": "x"}).status_code == 404
    assert rival_client.patch(f"{url}/progress", json={"progress": 90}).status_code == 404
    assert rival_client.put(f"{url}/consumption", json={"items": []}).status_code == 404
    assert rival_client.get(f"/api/costs/batches/{batch['id']}").status_code == 404
    assert rival_client.post(f"/api/costs/batches/{batch['id']}/expenses",
                             json={"category": "WATER", "amount": 1}).status_code == 404
    assert rival_client.get(f"/api/inventory/batches/{batch['id']}").status_code == 404
    assert rival_client.post("/api/inventory/adjustments", json={
        "raw_material_id": materials["tio2"]["id"], "direction": "OUT", "quantity": 1,
        "reason": "x"}).status_code == 404
    assert rival_client.get("/api/production/batches").get_json()["data"] == []
    assert rival_client.get("/api/inventory/movements").get_json()["data"]["total"] == 0
    for path in (f"/manufacturer/production/{batch['id']}", f"/manufacturer/costs/batches/{batch['id']}",
                 f"/manufacturer/inventory/raw-materials/{materials['tio2']['id']}/adjust"):
        assert rival_client.get(path).status_code == 404, path
    assert rival_client.post(f"/manufacturer/production/{batch['id']}/cancel",
                             data={"reason": "x"}).status_code == 404
    # A rival cannot plan production with this manufacturer's product or formulation.
    response = rival_client.post("/api/production/batches", json={
        "product_id": product["id"], "formulation_id": formulation["id"], "planned_quantity": 1})
    assert response.status_code == 400
    assert q1(app, "SELECT status FROM production_batches WHERE id = %s", (batch["id"],))["status"] == "IN_PROGRESS"


def test_admin_has_read_only_access(app, client, actions, maker):
    product, materials, formulation = setup_recipe(client)
    done = run_batch(client, product, formulation)
    admin = app.test_client()
    actions.create_admin()
    actions.login(ADMIN_EMAIL, "ADMIN", client=admin)

    assert admin.get("/api/production/batches").status_code == 400  # needs manufacturer_id
    scope = f"manufacturer_id={maker['id']}"
    assert len(admin.get(f"/api/production/batches?{scope}").get_json()["data"]) == 1
    assert admin.get(f"/api/production/batches/{done['id']}").get_json()["data"]["status"] == "COMPLETED"
    assert admin.get(f"/api/inventory/finished-goods?{scope}").status_code == 200
    assert admin.get(f"/api/costs/reports?{scope}").status_code == 200
    assert admin.get(f"/api/dashboard/stats?{scope}").get_json()["data"]["production"]["completed_batches"] == 1
    assert admin.post("/api/inventory/adjustments", json={}).status_code == 403
    assert admin.post(f"/api/costs/batches/{done['id']}/expenses", json={}).status_code == 403
    assert admin.get("/manufacturer/production").status_code == 403


# =========================================================================================
# Database
# =========================================================================================
def test_foreign_keys_tie_production_records_to_one_manufacturer(app, client, maker, rival):
    rival_client, rival_user = rival
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    rival_material = create_material(rival_client, material_code="R-1")

    with app.app_context():
        with pytest.raises(pymysql.err.IntegrityError):  # rival's batch with my product
            db.execute(
                "INSERT INTO production_batches (manufacturer_id, batch_number, batch_code, product_id, "
                "formulation_id, planned_quantity, unit) VALUES (%s, 1, 'X-1', %s, %s, 1, 'L')",
                (rival_user["id"], product["id"], formulation["id"]),
            )
        with pytest.raises(pymysql.err.IntegrityError):  # a rival's material in my batch
            db.execute(
                "INSERT INTO production_consumption (batch_id, manufacturer_id, raw_material_id, line_no, "
                "formula_quantity, formula_unit, planned_quantity, unit) "
                "VALUES (%s, %s, %s, 9, 1, 'kg', 1, 'kg')",
                (batch["id"], maker["id"], rival_material["id"]),
            )
        with pytest.raises(pymysql.err.IntegrityError):  # a batch for a product that does not exist
            db.execute(
                "INSERT INTO production_batches (manufacturer_id, batch_number, batch_code, product_id, "
                "formulation_id, planned_quantity, unit) VALUES (%s, 2, 'X-2', 999999, %s, 1, 'L')",
                (maker["id"], formulation["id"]),
            )
    # Products and materials used in production cannot be deleted.
    assert client.delete(f"/api/products/{product['id']}").status_code == 409
    assert client.delete(f"/api/raw-materials/{materials['tio2']['id']}").status_code == 409


def test_completion_rolls_back_entirely_on_failure(app, client, maker, monkeypatch):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    before = {k: stock(app, m) for k, m in materials.items()}
    movements = movement_count(app)

    def broken(*_args, **_kwargs):  # fails after stock was deducted and goods were added
        raise pymysql.err.OperationalError(2013, "Lost connection")

    monkeypatch.setattr(cost_module, "save_cost_record", broken)
    response = client.post(f"/api/production/batches/{batch['id']}/complete", json={
        "produced_quantity": 100, "consumption": planned_consumption(batch)})
    assert response.status_code == 500
    assert "database error" in response.get_json()["error"]["message"]

    assert {k: stock(app, m) for k, m in materials.items()} == before
    assert movement_count(app) == movements
    assert q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory")["n"] == 0
    row = q1(app, "SELECT status, actual_quantity FROM production_batches WHERE id = %s", (batch["id"],))
    assert row == {"status": "IN_PROGRESS", "actual_quantity": None}
    assert q1(app, "SELECT COUNT(*) AS n FROM production_consumption "
                   "WHERE batch_id = %s AND actual_quantity IS NOT NULL", (batch["id"],))["n"] == 0

    monkeypatch.undo()  # the same request now succeeds
    complete(client, batch["id"], consumption=planned_consumption(batch))


def test_production_data_is_persisted_exactly(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, "123.456", notes="Lot for Pune depot")
    start(client, batch["id"])
    complete(client, batch["id"], [{"pack_size": "4 L", "packs": 30}], planned_consumption(batch))

    row = q1(app, "SELECT * FROM production_batches WHERE id = %s", (batch["id"],))
    assert row["planned_quantity"] == Decimal("123.456") and row["actual_quantity"] == Decimal("120.000")
    assert row["notes"] == "Lot for Pune depot" and row["created_by"] == maker["id"]
    assert row["started_at"] <= row["completed_at"]
    caco3 = q1(app, "SELECT * FROM production_consumption WHERE batch_id = %s AND raw_material_id = %s",
               (batch["id"], materials["caco3"]["id"]))
    # 20 kg per 100 L x 1.23456 = 24.6912 kg -> 24.691 kg
    assert caco3["planned_quantity"] == Decimal("24.691") and caco3["actual_quantity"] == Decimal("24.691")
    assert caco3["formula_quantity"] == Decimal("20000.000") and caco3["formula_unit"] == "g"
    assert stock(app, materials["caco3"]) == Decimal("0.309")


def _complete_in_thread(app, manufacturer_id, batch_id, barrier, results):
    try:
        with app.test_request_context():
            barrier.wait(timeout=10)
            production_module.complete_batch(manufacturer_id, manufacturer_id, batch_id, [],
                                             produced=100)
        results.append("completed")
    except CatalogError as exc:
        results.append(exc.message)


def _two_started_batches(app, client):
    """Two batches in progress that each need 20 kg CaCO3 while only 25 kg remain."""
    product, materials, formulation = setup_recipe(client)
    client.post("/api/inventory/adjustments", json={"raw_material_id": materials["caco3"]["id"],
                                                    "direction": "IN", "quantity": 15, "reason": "x"})
    batches = [new_batch(client, product, formulation) for _ in range(2)]
    for batch in batches:
        start(client, batch["id"])
        client.put(f"/api/production/batches/{batch['id']}/consumption",
                   json={"items": planned_consumption(batch)})
    client.post("/api/inventory/adjustments", json={"raw_material_id": materials["caco3"]["id"],
                                                    "direction": "OUT", "quantity": 15, "reason": "Spoiled"})
    return materials, batches


def test_concurrent_completions_cannot_oversell_stock(app, client, maker):
    materials, batches = _two_started_batches(app, client)
    barrier, results = threading.Barrier(2), []
    threads = [threading.Thread(target=_complete_in_thread,
                                args=(app, maker["id"], b["id"], barrier, results)) for b in batches]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == 2 and results.count("completed") == 1
    assert any("Not enough stock" in r for r in results)
    assert stock(app, materials["caco3"]) == Decimal("5.000")
    assert movement_count(app, movement_type="PRODUCTION_CONSUMPTION",
                          raw_material_id=materials["caco3"]["id"]) == 1


def test_concurrent_duplicate_completion_deducts_once(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation)
    start(client, batch["id"])
    client.put(f"/api/production/batches/{batch['id']}/consumption",
               json={"items": planned_consumption(batch)})
    barrier, results = threading.Barrier(3), []
    threads = [threading.Thread(target=_complete_in_thread,
                                args=(app, maker["id"], batch["id"], barrier, results)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == 3 and results.count("completed") == 1
    assert sum("already been completed" in r for r in results) == 2
    assert stock(app, materials["tio2"]) == Decimal("485.000")
    assert q1(app, "SELECT actual_quantity FROM production_batches WHERE id = %s",
              (batch["id"],))["actual_quantity"] == Decimal("100.000")
    assert movement_count(app, movement_type="PRODUCTION_CONSUMPTION") == 5


def test_upgrade_gives_existing_stock_an_opening_movement(app, client, maker):
    """init-db (re)run on a Phase 3 database: materials with stock but no history
    get one opening entry; running it again adds nothing."""
    material = create_material(client)
    with app.app_context():
        db.execute("DELETE FROM inventory_transactions")  # as before Phase 4
        db.init_db()
        db.init_db()
        rows = db.query_all("SELECT movement_type, quantity_change, balance_after FROM "
                            "inventory_transactions WHERE raw_material_id = %s", (material["id"],))
    assert rows == [{"movement_type": "OPENING", "quantity_change": Decimal("500.000"),
                     "balance_after": Decimal("500.000")}]

"""Paint Packaging & Bucket Requirement Management.

Covers the bucket calculator (all five sizes, totals, remaining paint), the
bucket stock kept as raw materials, insufficient stock, the one-time deduction
on confirmation, the production quantity limit, finished goods, history,
filters, the PDF report and the integration with production.
"""
from decimal import Decimal

import pytest

from modules import packaging
from modules.catalog_common import CatalogError
from tests.test_phase3 import _sign_in, maker, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import (approve_quality, new_batch, planned_consumption, q1, qall,
                               reject_quality, run_batch, setup_recipe, start)

EXAMPLE = {1: 10, 2: 10, 4: 5, 10: 3, 20: 1}  # 29 buckets = 100 L


# --- Helpers --------------------------------------------------------------------------
def stock_materials(client, materials):
    for material in materials.values():
        response = client.post("/api/inventory/adjustments", json={
            "raw_material_id": material["id"], "direction": "IN", "quantity": 1000,
            "reason": "Stock for packaging tests"})
        assert response.status_code in (200, 201), response.get_json()


def complete_unpacked(client, product, formulation, quantity=100, produced=None, expected=200,
                      approve=True):
    """Complete a batch (the total quantity produced) and, unless ``approve`` is False,
    approve its quality test - packaging is allowed only after that."""
    batch = new_batch(client, product, formulation, quantity)
    start(client, batch["id"])
    response = client.post(f"/api/production/batches/{batch['id']}/complete", json={
        "produced_quantity": produced if produced is not None else quantity,
        "consumption": planned_consumption(batch)})
    assert response.status_code == expected, response.get_json()
    if expected != 200:
        return response.get_json()
    if approve:
        approve_quality(client, batch["id"])
    return response.get_json()["data"]


def recipe(client):
    product, materials, formulation = setup_recipe(client)
    stock_materials(client, materials)
    return product, formulation


def buckets(app, maker_id):
    return {r["bucket_litres"]: r for r in qall(
        app, "SELECT * FROM raw_materials WHERE manufacturer_id = %s AND bucket_litres IS NOT NULL",
        (maker_id,))}


def add_buckets(client, app, maker_id, per_size=50):
    client.get("/manufacturer/packaging")  # creates the five bucket materials
    for row in buckets(app, maker_id).values():
        response = client.post("/api/inventory/adjustments", json={
            "raw_material_id": row["id"], "direction": "IN", "quantity": per_size,
            "reason": "Empty buckets received"})
        assert response.status_code in (200, 201), response.get_json()


def form(counts, action="confirm", note=""):
    data = {f"buckets_{s}": str(n) for s, n in counts.items()}
    data.update(action=action, note=note)
    return data


def pack(client, batch, counts, action="confirm"):
    return client.post(f"/manufacturer/packaging/batch/{batch['id']}", data=form(counts, action))


def lots(app, batch):
    return {r["pack_size"]: r for r in qall(
        app, "SELECT * FROM finished_goods_inventory WHERE batch_id = %s", (batch["id"],))}


def count(app, table):
    return q1(app, f"SELECT COUNT(*) AS n FROM {table}")["n"]


# =========================================================================================
# The calculator
# =========================================================================================
def test_the_specification_example_packs_100_litres_in_29_buckets():
    result = packaging.calculate(EXAMPLE, Decimal("100"))
    assert [(l["size"], l["buckets"], l["capacity"]) for l in result["lines"]] == [
        (1, 10, 10), (2, 10, 20), (4, 5, 20), (10, 3, 30), (20, 1, 20)]
    assert result["total_buckets"] == 29
    assert result["capacity"] == Decimal("100") and result["packed"] == Decimal("100")
    assert result["remaining"] == Decimal("0") and result["ok"]


@pytest.mark.parametrize("size", [1, 2, 4, 10, 20])
def test_each_bucket_size_is_calculated(size):
    result = packaging.calculate({size: 3}, Decimal("1000"))
    line = [l for l in result["lines"] if l["size"] == size][0]
    assert line["buckets"] == 3 and line["capacity"] == Decimal(3 * size)
    assert result["total_buckets"] == 3 and result["capacity"] == Decimal(3 * size)
    assert result["remaining"] == Decimal(1000 - 3 * size)
    assert all(l["buckets"] == 0 for l in result["lines"] if l["size"] != size)


def test_remaining_unpacked_paint():
    result = packaging.calculate({20: 2, 4: 1}, Decimal("100"))
    assert result["capacity"] == Decimal("44") and result["packed"] == Decimal("44")
    assert result["remaining"] == Decimal("56")
    assert packaging.calculate({1: 1}, Decimal("2.5"))["remaining"] == Decimal("1.5")


def test_more_than_the_produced_quantity_is_refused():
    result = packaging.calculate({20: 6}, Decimal("100"))
    assert result["over"] and not result["ok"] and result["packed"] == 0
    assert result["problems"][0] == ("Total bucket capacity (120 L) exceeds available production "
                                     "quantity (100 L). Please reduce the bucket quantities.")
    assert "at least one size" in packaging.calculate({}, Decimal("100"))["problems"][0]


def test_insufficient_bucket_stock_is_reported():
    stock = {s: {"available": 4, "status": "ACTIVE"} for s in packaging.BUCKET_SIZES}
    result = packaging.calculate({1: 10, 20: 2}, Decimal("100"), stock)
    assert not result["ok"]
    assert [l["short"] for l in result["lines"]] == [6, 0, 0, 0, 0]
    assert any("Not enough empty 1 L buckets: 4 in stock, 10 needed" in p
               for p in result["problems"])


@pytest.mark.parametrize("value", ["-1", "1.5", "abc", True, "2000000"])
def test_bucket_counts_must_be_whole_numbers(value):
    with pytest.raises(CatalogError):
        packaging.parse_counts({"buckets_4": value})


def test_empty_counts_are_zero():
    assert packaging.parse_counts({"buckets_1": "", "buckets_20": "3"}) == {
        1: 0, 2: 0, 4: 0, 10: 0, 20: 3}


# =========================================================================================
# Production integration
# =========================================================================================
def test_batch_completed_to_pack_later_waits_for_packaging(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    assert batch["status"] == "COMPLETED" and batch["actual_quantity"] == 100.0
    assert count(app, "finished_goods_inventory") == 0  # nothing packed yet
    html = client.get("/manufacturer/packaging").get_data(as_text=True)
    assert batch["batch_code"] in html and "Quality-approved batches waiting for packaging" in html
    detail = client.get(f"/manufacturer/production/{batch['id']}").get_data(as_text=True)
    assert "100 L unpacked" in detail and "Pack this batch" in detail


def test_completion_records_the_quantity_and_packs_nothing(app, client, maker):
    product, formulation = recipe(client)
    batch = new_batch(client, product, formulation, 100)
    start(client, batch["id"])
    url = f"/api/production/batches/{batch['id']}/complete"
    packs = client.post(url, json={"produced_quantity": 100,
                                   "packaging": [{"pack_size": "20 L", "packs": 1}],
                                   "consumption": planned_consumption(batch)})
    assert packs.status_code == 409
    assert "only after the batch passes quality testing" in packs.get_json()["error"]["message"]
    zero = client.post(url, json={"produced_quantity": 0, "consumption": planned_consumption(batch)})
    assert zero.status_code == 400
    assert q1(app, "SELECT status FROM production_batches WHERE id = %s",
              (batch["id"],))["status"] == "IN_PROGRESS"


def test_completion_page_offers_pack_later(app, client, maker):
    product, formulation = recipe(client)
    batch = new_batch(client, product, formulation, 100)
    start(client, batch["id"])
    html = client.get(f"/manufacturer/production/{batch['id']}").get_data(as_text=True)
    assert 'name="produced_quantity"' in html
    data = {f"actual_{r['raw_material_id']}": str(r["planned_quantity"])
            for r in batch["requirements"]}
    data.update(action="complete", produced_quantity="80")
    assert client.post(f"/manufacturer/production/{batch['id']}/consumption",
                       data=data).status_code == 302
    row = q1(app, "SELECT status, actual_quantity FROM production_batches WHERE id = %s",
             (batch["id"],))
    assert row["status"] == "COMPLETED" and row["actual_quantity"] == Decimal("80.000")


def test_batches_packed_at_completion_are_fully_packed(app, client, maker):
    product, formulation = recipe(client)
    batch = run_batch(client, product, formulation, 100,
                      [{"pack_size": "20 L", "packs": 4}, {"pack_size": "4 L", "packs": 5}])
    with app.test_request_context():
        state = packaging.get_batch(maker["id"], batch["id"])
    assert state["produced_l"] == Decimal("100") and state["unpacked_l"] == 0
    assert state["packing_state"] == "done"
    with app.test_request_context():
        waiting = packaging.dashboard(maker["id"])["waiting"]
    assert batch["id"] not in [b["id"] for b in waiting]


# =========================================================================================
# Bucket inventory and packaging confirmation
# =========================================================================================
def test_bucket_stock_is_kept_as_raw_materials(app, client, maker):
    html = client.get("/manufacturer/packaging").get_data(as_text=True)
    rows = buckets(app, maker["id"])
    assert sorted(rows) == [1, 2, 4, 10, 20]
    assert all(r["unit"] == "pcs" and r["current_stock"] == 0 and r["category"] == "Packaging"
               for r in rows.values())
    assert "Available empty bucket stock" in html and "Out of stock" in html
    client.get("/manufacturer/packaging")  # opening it again creates nothing new
    assert len(buckets(app, maker["id"])) == 5
    # Buckets are packaging, not formulation ingredients.
    product, formulation = recipe(client)
    page = client.get("/manufacturer/formulations/new").get_data(as_text=True)
    assert "Empty paint bucket" not in page


def test_packing_without_bucket_stock_changes_nothing(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    client.get("/manufacturer/packaging")
    response = pack(client, batch, {20: 1})
    assert response.status_code == 400
    assert "Not enough empty 20 L buckets: 0 in stock, 1 needed" in response.get_data(as_text=True)
    assert count(app, "packaging_runs") == 0 and lots(app, batch) == {}
    assert all(r["current_stock"] == 0 for r in buckets(app, maker["id"]).values())


def test_confirmed_packaging_deducts_buckets_and_adds_finished_goods(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    add_buckets(client, app, maker["id"], 50)

    # "Calculate" only shows the figures: nothing is deducted.
    checked = pack(client, batch, EXAMPLE, action="check")
    assert checked.status_code == 200
    html = checked.get_data(as_text=True)
    assert "Confirm to pack" in html and "29 buckets" in html
    assert all(r["current_stock"] == 50 for r in buckets(app, maker["id"]).values())

    response = pack(client, batch, EXAMPLE)
    assert response.status_code == 302 and "/manufacturer/packaging/runs/PKG-" in response.headers["Location"]
    run = q1(app, "SELECT * FROM packaging_runs")
    assert run["packaging_code"] == f"PKG-{maker['id']:03d}-00001"
    assert run["total_buckets"] == 29 and run["total_litres"] == Decimal("100.000")
    assert run["unpacked_before"] == Decimal("100.000") and run["unpacked_after"] == 0
    stock = {s: int(r["current_stock"]) for s, r in buckets(app, maker["id"]).items()}
    assert stock == {1: 40, 2: 40, 4: 45, 10: 47, 20: 49}
    packed = {size: (r["quantity_produced"], r["quantity_available"], r["pack_unit"])
              for size, r in lots(app, batch).items()}
    assert packed == {"1 L": (10, 10, "L"), "2 L": (10, 10, "L"), "4 L": (5, 5, "L"),
                      "10 L": (3, 3, "L"), "20 L": (1, 1, "L")}
    items = qall(app, "SELECT bucket_litres, buckets FROM packaging_run_items ORDER BY bucket_litres")
    assert [(i["bucket_litres"], i["buckets"]) for i in items] == list(EXAMPLE.items())
    moves = qall(app, "SELECT quantity_change FROM inventory_transactions WHERE item_type = "
                      "'RAW_MATERIAL' AND reason LIKE 'Packaging PKG-%%' ORDER BY quantity_change")
    assert sorted(int(m["quantity_change"]) for m in moves) == [-10, -10, -5, -3, -1]

    page = client.get(response.headers["Location"]).get_data(as_text=True)
    assert "Packaging completed" in page and "100 L" in page
    # Everything is packed now: packing again is refused and changes nothing.
    again = pack(client, batch, {1: 1})
    text = again.get_data(as_text=True)
    assert again.status_code == 400 and "All the paint of this batch has been packed" in text
    assert "exceeds available production quantity (0 L)" in text
    assert count(app, "packaging_runs") == 1


def test_packaging_in_several_steps_never_exceeds_the_batch(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100, produced=50)
    add_buckets(client, app, maker["id"], 100)
    assert pack(client, batch, {20: 1, 10: 1}).status_code == 302   # 30 L, 20 L left
    over = pack(client, batch, {20: 1, 1: 1})                         # 21 L > 20 L
    assert over.status_code == 400 and "Total bucket capacity (21 L) exceeds available production quantity (20 L)" in \
        over.get_data(as_text=True)
    assert pack(client, batch, {20: 1}).status_code == 302           # the rest, same size
    lot20 = lots(app, batch)["20 L"]
    assert lot20["quantity_produced"] == 2 and lot20["quantity_available"] == 2  # one lot per size
    runs = qall(app, "SELECT unpacked_before, unpacked_after FROM packaging_runs ORDER BY id")
    assert [(r["unpacked_before"], r["unpacked_after"]) for r in runs] == [
        (Decimal("50.000"), Decimal("20.000")), (Decimal("20.000"), Decimal("0.000"))]
    assert int(buckets(app, maker["id"])[20]["current_stock"]) == 98


def test_a_shortage_of_one_size_deducts_nothing(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    add_buckets(client, app, maker["id"], 5)
    response = pack(client, batch, {1: 5, 4: 6})
    assert response.status_code == 400 and "1 short" in response.get_data(as_text=True)
    assert all(int(r["current_stock"]) == 5 for r in buckets(app, maker["id"]).values())
    assert lots(app, batch) == {} and count(app, "packaging_runs") == 0


def test_invalid_counts_show_a_validation_error(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    response = client.post(f"/manufacturer/packaging/batch/{batch['id']}",
                           data={"buckets_1": "-2", "action": "confirm"})
    assert response.status_code == 400 and "whole number of buckets" in response.get_data(as_text=True)
    assert count(app, "packaging_runs") == 0


def test_kg_batches_are_packed_in_their_own_pack_sizes(app, client, maker):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    add_buckets(client, app, maker["id"], 10)
    with app.app_context():
        from database.db import execute
        execute("UPDATE production_batches SET unit = 'kg' WHERE id = %s", (batch["id"],))
        execute("UPDATE products SET packaging_sizes = '5 kg, 20 kg' WHERE id = %s",
                (product["id"],))
    page = client.get(f"/manufacturer/packaging/batch/{batch['id']}").get_data(as_text=True)
    assert 'name="pack_count"' in page and "data-bucket-calc" not in page
    url = f"/manufacturer/packaging/batch/{batch['id']}"
    over = client.post(url, data={"pack_size": ["5 kg", "20 kg"], "pack_count": ["1", "5"]})
    assert over.status_code == 400 and "Total packed quantity (105 kg) exceeds" in \
        over.get_data(as_text=True)
    ok = client.post(url, data={"pack_size": ["5 kg", "20 kg"], "pack_count": ["4", "3"]})
    assert ok.status_code == 302
    assert {k: v["quantity_available"] for k, v in lots(app, batch).items()} == {"5 kg": 4, "20 kg": 3}
    # No buckets are used for kg packs.
    assert all(int(r["current_stock"]) == 10 for r in buckets(app, maker["id"]).values())
    with app.test_request_context():
        assert packaging.get_batch(maker["id"], batch["id"])["unpacked_l"] == Decimal("20")


def test_other_manufacturers_batches_are_not_found(app, client, maker, rival):
    product, formulation = recipe(client)
    batch = complete_unpacked(client, product, formulation, 100)
    other, _ = rival
    assert other.get(f"/manufacturer/packaging/batch/{batch['id']}").status_code == 404
    assert other.post(f"/manufacturer/packaging/batch/{batch['id']}",
                      data=form({1: 1})).status_code == 404


# =========================================================================================
# History, reports, dashboard
# =========================================================================================
def test_history_filters_and_pdf_report(app, client, maker):
    product, formulation = recipe(client)
    first = complete_unpacked(client, product, formulation, 100)
    second = complete_unpacked(client, product, formulation, 100)
    add_buckets(client, app, maker["id"], 100)
    pack(client, first, EXAMPLE)
    pack(client, second, {20: 2})

    html = client.get("/manufacturer/packaging/history").get_data(as_text=True)
    assert html.count("PKG-") >= 2 and "Bucket usage by size" in html
    only = client.get(f"/manufacturer/packaging/history?batch_id={second['id']}").get_data(as_text=True)
    assert f"PKG-{maker['id']:03d}-00002" in only and f"PKG-{maker['id']:03d}-00001" not in only
    by_product = client.get(f"/manufacturer/packaging/history?product_id={product['id']}")
    assert by_product.status_code == 200

    pdf = client.get(f"/manufacturer/packaging/history.pdf?batch_id={first['id']}")
    assert pdf.status_code == 200 and pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF") and b"Paint Packaging Report" in pdf.data
    assert b"PKG-" in pdf.data and b"Bucket usage by size" in pdf.data

    dash = client.get("/manufacturer/packaging").get_data(as_text=True)
    assert "Total buckets used" in dash and "31" in dash          # 29 + 2
    assert "Recent packaging activity" in dash and "140 L" in dash  # 100 + 40 packed


def test_packaging_is_in_the_manufacturer_navigation_only(app, client, maker, actions):
    html = client.get("/dashboard/manufacturer").get_data(as_text=True)
    assert 'href="/manufacturer/packaging"' in html
    other = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "dist@example.com", client=other)
    assert other.get("/manufacturer/packaging").status_code == 403
    assert app.test_client().get("/manufacturer/packaging").status_code == 302


# =========================================================================================
# Bucket capacity against the quantity produced (Packaging page, after approval)
# =========================================================================================
def material_stock(app, maker_id):
    return {r["id"]: r["current_stock"] for r in qall(
        app, "SELECT id, current_stock FROM raw_materials WHERE manufacturer_id = %s "
             "AND bucket_litres IS NULL", (maker_id,))}


ACCEPTED = [
    ({20: 4}, 80),                          # 80 L
    ({20: 4, 10: 1, 4: 1, 1: 1}, 95),       # 95 L
    ({20: 5}, 100),                         # 100 L
    ({1: 10, 2: 10, 4: 5, 10: 3, 20: 1}, 100),
]


@pytest.mark.parametrize("counts, capacity", ACCEPTED)
def test_bucket_capacity_up_to_the_quantity_is_accepted(app, client, maker, counts, capacity):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    batch = complete_unpacked(client, product, formulation, 100)
    response = pack(client, batch, counts)
    assert response.status_code == 302, response.get_data(as_text=True)[-1500:]
    row = q1(app, "SELECT status, actual_quantity FROM production_batches WHERE id = %s",
             (batch["id"],))
    assert row["status"] == "COMPLETED" and row["actual_quantity"] == Decimal("100.000")
    # Only the buckets used are deducted, and the packs are in finished paint stock.
    stock = {s: int(r["current_stock"]) for s, r in buckets(app, maker["id"]).items()}
    assert stock == {s: 50 - counts.get(s, 0) for s in packaging.BUCKET_SIZES}
    assert {k: v["quantity_available"] for k, v in lots(app, batch).items()} == {
        f"{s} L": n for s, n in counts.items()}
    # The rest is not lost: it stays unpacked and is listed in finished paint stock.
    run = q1(app, "SELECT * FROM packaging_runs WHERE batch_id = %s", (batch["id"],))
    assert run["total_litres"] == Decimal(capacity)
    assert run["unpacked_after"] == Decimal(100 - capacity)
    with app.test_request_context():
        state = packaging.get_batch(maker["id"], batch["id"])
    assert state["packed_l"] == Decimal(capacity) and state["unpacked_l"] == Decimal(100 - capacity)
    page = client.get("/manufacturer/inventory/finished-goods").get_data(as_text=True)
    if capacity < 100:
        assert "Unpacked paint (not yet in buckets)" in page and f"{100 - capacity} L" in page
    else:
        assert "Unpacked paint (not yet in buckets)" not in page
    # Raw materials were deducted once (one movement per ingredient).
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE batch_id = %s AND "
                   "movement_type = 'PRODUCTION_CONSUMPTION'", (batch["id"],))["n"] == 5


@pytest.mark.parametrize("counts, capacity", [({20: 5, 1: 1}, 101), ({20: 9}, 180)])
def test_bucket_capacity_above_the_quantity_is_refused(app, client, maker, counts, capacity):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    batch = complete_unpacked(client, product, formulation, 100)
    before = material_stock(app, maker["id"])
    response = pack(client, batch, counts)
    assert response.status_code == 400
    assert (f"Total bucket capacity ({capacity} L) exceeds available production quantity (100 L). "
            "Please reduce the bucket quantities.") in response.get_data(as_text=True)
    # Nothing happened: no stock moved, nothing packed.
    assert material_stock(app, maker["id"]) == before
    assert all(int(r["current_stock"]) == 50 for r in buckets(app, maker["id"]).values())
    assert lots(app, batch) == {} and count(app, "packaging_runs") == 0


def test_pack_page_has_the_live_calculator(app, client, maker):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    batch = complete_unpacked(client, product, formulation, 100)
    page = client.get(f"/manufacturer/packaging/batch/{batch['id']}").get_data(as_text=True)
    assert "data-bucket-calc" in page and 'name="buckets_20"' in page and "packaging.js" in page
    assert 'data-unpacked="100' in page
    assert pack(client, batch, {20: 9}).status_code == 400
    assert pack(client, batch, {20: 4}).status_code == 302
    assert lots(app, batch)["20 L"]["quantity_available"] == 4


def test_production_quantity_changed_from_100_to_150(app, client, maker):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    counts = {20: 7, 10: 1}  # 150 L
    small = complete_unpacked(client, product, formulation, 100, produced=100)
    refused = pack(client, small, counts)
    assert refused.status_code == 400
    assert "(150 L) exceeds available production quantity (100 L)" in refused.get_data(as_text=True)
    # A batch that actually produced 150 L: the same buckets now fit exactly.
    big = complete_unpacked(client, product, formulation, 100, produced=150)
    assert big["actual_quantity"] == 150.0
    assert pack(client, big, counts).status_code == 302
    with app.test_request_context():
        state = packaging.get_batch(maker["id"], big["id"])
    assert state["packed_l"] == Decimal("150") and state["unpacked_l"] == 0
    # 180 L would still be too much for 150 L.
    assert packaging.calculate({20: 9}, Decimal("150"))["problems"][0].startswith(
        "Total bucket capacity (180 L) exceeds available production quantity (150 L)")


def test_no_buckets_selected_keeps_all_paint_unpacked(app, client, maker):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    batch = complete_unpacked(client, product, formulation, 100)
    assert lots(app, batch) == {} and count(app, "packaging_runs") == 0
    with app.test_request_context():
        assert packaging.get_batch(maker["id"], batch["id"])["unpacked_l"] == Decimal("100")
    refused = pack(client, batch, {})
    assert refused.status_code == 400 and "at least one size" in refused.get_data(as_text=True)
    assert all(int(r["current_stock"]) == 50 for r in buckets(app, maker["id"]).values())


def test_packing_checks_bucket_stock(app, client, maker):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 2)
    batch = complete_unpacked(client, product, formulation, 100)
    response = pack(client, batch, {20: 3})
    assert response.status_code == 400
    assert "Not enough empty 20 L buckets: 2 in stock, 3 needed" in response.get_data(as_text=True)
    assert int(buckets(app, maker["id"])[20]["current_stock"]) == 2 and lots(app, batch) == {}


def test_completion_needs_the_total_quantity_and_takes_no_buckets(app, client, maker):
    product, formulation = recipe(client)
    batch = new_batch(client, product, formulation, 100)
    start(client, batch["id"])
    url = f"/api/production/batches/{batch['id']}/complete"
    with_buckets = client.post(url, json={"produced_quantity": 100, "buckets": {"20": 1},
                                          "consumption": planned_consumption(batch)})
    assert with_buckets.status_code == 409
    missing = client.post(url, json={"consumption": planned_consumption(batch)})
    assert missing.status_code == 400 and "total quantity produced" in \
        missing.get_json()["error"]["message"]
    assert q1(app, "SELECT status FROM production_batches WHERE id = %s",
              (batch["id"],))["status"] == "IN_PROGRESS"


@pytest.mark.parametrize("decision", [None, "REJECT"])
def test_untested_or_rejected_batches_cannot_be_packed(app, client, maker, decision):
    product, formulation = recipe(client)
    add_buckets(client, app, maker["id"], 50)
    batch = complete_unpacked(client, product, formulation, 100, approve=False)
    if decision:
        reject_quality(client, batch["id"])
    page = client.get(f"/manufacturer/packaging/batch/{batch['id']}")
    assert page.status_code == 200 and "data-bucket-calc" not in page.get_data(as_text=True)
    response = pack(client, batch, {20: 1})
    assert response.status_code == 409
    assert lots(app, batch) == {} and count(app, "packaging_runs") == 0
    assert all(int(r["current_stock"]) == 50 for r in buckets(app, maker["id"]).values())

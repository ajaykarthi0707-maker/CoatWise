"""Final stage - cross-module integration.

One business flow through the pages a user clicks, checking after each step
that the other modules see the change in MySQL: purchase -> production ->
quality approval and QR code -> distributor order (reserve, dispatch, deliver)
-> dealer order (cancel releases, dispatch deducts) -> dashboards and reports.
Run with:  python -m pytest -v tests/test_integration.py"""
import re
from decimal import Decimal

from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import pack_in_buckets, q1, qall, setup_recipe, stock, stock_buckets
from tests.test_phase5 import GOOD, standard_parameters, start_test, submit
from tests.test_phase6 import dealer, distributor, lot  # noqa: F401  (fixtures)
from tests.test_phase7 import raw, report


def tiles(client, path):
    html = client.get(path).get_data(as_text=True)
    return dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">([^<]+)<',
                           html))


def status(app, number):
    return q1(app, "SELECT status FROM orders WHERE order_number = %s", (number,))["status"]


def new_order_number(app, buyer_id):
    return q1(app, "SELECT order_number FROM orders WHERE buyer_id = %s ORDER BY id DESC LIMIT 1",
              (buyer_id,))["order_number"]


def test_one_business_flow_across_every_module(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    shop, shop_user = dealer
    product, materials, formulation = setup_recipe(client)
    caco3 = materials["caco3"]

    # 1. A purchase updates raw material stock and its movement history.
    before = Decimal(stock(app, caco3))
    response = client.post(f"/manufacturer/inventory/raw-materials/{caco3['id']}/purchase",
                           data={"quantity": "100", "supplier_name": "Kronos Chemicals",
                                 "unit_price": "40"})
    assert response.status_code == 302
    assert Decimal(stock(app, caco3)) == before + 100
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE raw_material_id = %s "
                   "AND movement_type = 'PURCHASE'", (caco3["id"],))["n"] == 1

    # 2. Production through the pages deducts raw materials once; after quality
    #    approval the paint is packed into finished paint stock.
    response = client.post("/manufacturer/production/new", data={
        "product_id": product["id"], "formulation_id": formulation["id"],
        "planned_quantity": "100", "unit": "L", "action": "plan"})
    batch_id = int(response.headers["Location"].rstrip("/").split("/")[-1])
    client.post(f"/manufacturer/production/{batch_id}/start")
    needed = {r["raw_material_id"]: Decimal(r["planned_quantity"]) for r in qall(
        app, "SELECT raw_material_id, planned_quantity FROM production_consumption "
             "WHERE batch_id = %s", (batch_id,))}
    stock_before = {m["id"]: Decimal(stock(app, m)) for m in materials.values()}
    form = {f"actual_{mid}": str(q) for mid, q in needed.items()}
    form.update(action="complete", produced_quantity="100")
    client.post(f"/manufacturer/production/{batch_id}/consumption", data=form)
    batch = q1(app, "SELECT * FROM production_batches WHERE id = %s", (batch_id,))
    assert batch["status"] == "COMPLETED"
    for material in materials.values():
        assert Decimal(stock(app, material)) == stock_before[material["id"]] - needed[material["id"]]
    assert lot(app, batch_id, "20 L") is None  # nothing to sell before quality approval

    # 3. Quality approval, packing, then the QR code shows this batch.
    params = standard_parameters(client)
    submit(client, start_test(client, {"id": batch_id}), params, GOOD)
    stock_buckets(client)
    pack_in_buckets(client, batch_id, [{"pack_size": "20 L", "packs": 4},
                                       {"pack_size": "4 L", "packs": 5}])
    assert lot(app, batch_id, "20 L")["quantity_available"] == 4
    assert lot(app, batch_id, "4 L")["quantity_available"] == 5
    assert tiles(client, "/dashboard/manufacturer")["Finished paint stock"] == "9"

    client.post("/manufacturer/passports/issue", data={"batch_id": batch_id})
    passport = q1(app, "SELECT * FROM digital_product_passports WHERE batch_id = %s", (batch_id,))
    public = app.test_client().get(f"/verify/{passport['verify_token']}").get_data(as_text=True)
    assert batch["batch_code"] in public and product["product_name"] in public
    assert passport["passport_code"] in dist.get(
        f"/distributor/paint-passport?code={passport['passport_code']}",
        follow_redirects=True).get_data(as_text=True)

    # 4. Distributor -> manufacturer: accept reserves, dispatch deducts, delivery adds stock.
    response = dist.post("/distributor/orders/new", data={
        "supplier_id": maker["id"], "product_id": [product["id"]], "pack_size": ["20 L"],
        "quantity": ["3"]})
    assert response.status_code == 302
    number = new_order_number(app, dist_user["id"])
    assert tiles(client, "/dashboard/manufacturer")["Orders awaiting decision"] == "1"
    client.post(f"/orders/{number}/accept")
    assert (lot(app, batch_id, "20 L")["quantity_available"],
            lot(app, batch_id, "20 L")["quantity_reserved"]) == (1, 3)
    assert tiles(client, "/dashboard/manufacturer")["Finished paint stock"] == "6"
    client.post(f"/orders/{number}/process")
    client.post(f"/orders/{number}/dispatch", data={"status": "DISPATCHED",
                                                    "transporter_name": "VRL Logistics"})
    shipped = lot(app, batch_id, "20 L")
    assert (shipped["quantity_reserved"], shipped["quantity_dispatched"]) == (0, 3)
    dist.post(f"/orders/{number}/confirm-delivery")
    assert status(app, number) == "DELIVERED"
    assert tiles(dist, "/dashboard/distributor")["Available stock"] == "3"

    # 5. Dealer -> distributor: a cancelled order releases stock, a delivered one deducts it.
    dist.post("/distributor/inventory/price", data={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert product["product_name"] in shop.get("/dealer/products").get_data(as_text=True)
    order_form = {"supplier_id": dist_user["id"], "product_id": [product["id"]],
                  "pack_size": ["20 L"], "quantity": ["2"]}
    assert shop.post("/dealer/place-order", data=order_form).status_code == 302
    cancelled = new_order_number(app, shop_user["id"])
    dist.post(f"/orders/{cancelled}/accept")
    assert tiles(dist, "/dashboard/distributor")["Available stock"] == "1"
    # A confirmed order is cancelled on request, once the supplier approves it.
    shop.post(f"/orders/{cancelled}/cancel-request", data={"reason": "Changed my mind"})
    assert status(app, cancelled) == "STOCK_RESERVED"
    dist.post(f"/orders/{cancelled}/cancel-request/approve")
    assert status(app, cancelled) == "CANCELLED"
    assert tiles(dist, "/dashboard/distributor")["Available stock"] == "3"

    # Ordering more than the distributor holds is refused; nothing is created.
    orders_before = q1(app, "SELECT COUNT(*) AS n FROM orders")["n"]
    shop.post("/dealer/place-order", data={**order_form, "quantity": ["9"]})
    assert q1(app, "SELECT COUNT(*) AS n FROM orders")["n"] == orders_before

    shop.post("/dealer/place-order", data=order_form)
    sold = new_order_number(app, shop_user["id"])
    dist.post(f"/orders/{sold}/accept")
    dist.post(f"/orders/{sold}/process")
    dist.post(f"/orders/{sold}/dispatch", data={"status": "DISPATCHED",
                                                "transporter_name": "Gati Express"})
    shop.post(f"/orders/{sold}/confirm-delivery")
    assert status(app, sold) == "DELIVERED"
    held = q1(app, "SELECT quantity_available, quantity_reserved, quantity_dispatched "
                   "FROM distributor_stock WHERE distributor_id = %s", (dist_user["id"],))
    assert (held["quantity_available"], held["quantity_reserved"],
            held["quantity_dispatched"]) == (1, 0, 2)
    assert tiles(shop, "/dashboard/dealer")["Delivered"] == "1"

    # 6. Reports reflect production, purchases, orders and sales.
    made = report(client)
    assert raw(made, "production", "Completed Batches") == 1
    assert raw(made, "orders", "Total Orders Received") == 1
    assert raw(made, "orders", "Delivered") == 1
    total = q1(app, "SELECT total_amount FROM orders WHERE order_number = %s", (number,))
    bought = report(dist)
    assert raw(bought, "purchases", "Total Purchases") == 1
    assert Decimal(str(raw(bought, "purchases", "Total Purchase Value"))) == total["total_amount"]
    assert raw(bought, "sales", "Orders from Customers") == 2
    assert Decimal(str(raw(bought, "sales", "Total Sales Value"))) == Decimal("10800.00")
    shop_report = report(shop)
    assert raw(shop_report, "orders", "Delivered") == 1
    assert raw(shop_report, "orders", "Cancelled") == 1

    # 7. Every stock change left a movement record; the books balance.
    for material in materials.values():
        assert Decimal(stock(app, material)) == Decimal(q1(
            app, "SELECT SUM(quantity_change) AS s FROM inventory_transactions "
                 "WHERE raw_material_id = %s", (material["id"],))["s"])
    lots = q1(app, "SELECT SUM(quantity_produced) AS made, SUM(quantity_available + "
                   "quantity_reserved + quantity_dispatched) AS accounted "
                   "FROM finished_goods_inventory WHERE batch_id = %s", (batch_id,))
    assert lots["made"] == lots["accounted"] == 9

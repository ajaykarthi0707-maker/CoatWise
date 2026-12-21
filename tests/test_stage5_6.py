"""Simplification Stages 5 and 6 - the production screens (plan, check stock,
start, complete, history, QR Paint Passport) and the order screens (simple
statuses, accept -> process -> dispatch -> deliver, tiles and filters,
dashboards). The services behind them are covered by the Phase 4-6 tests;
these tests drive the simplified pages the way a user does.
Run with:  python -m pytest -v tests/test_stage5_6.py"""
import re
from decimal import Decimal

from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import (approve_quality, new_batch, pack_in_buckets, q1, qall, run_batch,
                               setup_recipe, start, stock, stock_buckets)
from tests.test_phase5 import GOOD, completed_batch, pack, standard_parameters, start_test, submit
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    act,
    dealer,
    delivered_to_distributor,
    distributor,
    line,
    lot,
    place,
    stocked,
)


def batch_row(app, batch_id):
    return q1(app, "SELECT * FROM production_batches WHERE id = %s", (batch_id,))


def order_status(app, order):
    return q1(app, "SELECT status FROM orders WHERE id = %s", (order["id"],))["status"]


def page(client, path):
    response = client.get(path)
    assert response.status_code == 200, response.get_data(as_text=True)[-800:]
    return response.get_data(as_text=True)


def flashes(client):
    with client.session_transaction() as session:
        return " ".join(message for _, message in session.get("_flashes", []))


# =========================================================================================
# Stage 5 - Production
# =========================================================================================
def test_new_batch_form_is_simple_and_creates_a_planned_batch(app, client, maker):
    product, _, formulation = setup_recipe(client)
    html = page(client, "/manufacturer/production/new")
    assert "Check stock" in html and "Create batch" in html
    assert "Save as draft" not in html and "planned_start_date" not in html

    response = client.post("/manufacturer/production/new", data={
        "product_id": product["id"], "formulation_id": formulation["id"],
        "planned_quantity": "50", "unit": "L", "action": "plan"})
    assert response.status_code == 302
    batch_id = int(response.headers["Location"].rstrip("/").split("/")[-1])
    batch = batch_row(app, batch_id)
    assert batch["status"] == "PLANNED"
    assert re.fullmatch(r"PB-\d{3,}-\d{5}", batch["batch_code"])
    # Planned requirements were calculated; nothing was deducted.
    lines = qall(app, "SELECT planned_quantity FROM production_consumption WHERE batch_id = %s",
                 (batch_id,))
    assert len(lines) == 5 and all(Decimal(l["planned_quantity"]) > 0 for l in lines)
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE batch_id = %s",
              (batch_id,))["n"] == 0


def test_check_stock_shows_the_shortage_and_a_purchase_link(client, maker):
    product, materials, formulation = setup_recipe(client)
    # 200 L needs 40 kg of CaCO3; only 25 kg is in stock.
    response = client.post("/manufacturer/production/new", data={
        "product_id": product["id"], "formulation_id": formulation["id"],
        "planned_quantity": "200", "unit": "L", "action": "preview"})
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Short by 15 kg" in html
    caco3 = materials["caco3"]
    assert f"/manufacturer/inventory/raw-materials/{caco3['id']}/purchase" in html
    assert "production cannot start until the missing stock is purchased" in html


def test_production_cannot_start_when_raw_material_is_short(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, 200)
    html = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Not enough raw material" in html and "Short by 15 kg" in html
    assert re.search(r'<button[^>]*disabled[^>]*>\s*<i[^>]*></i> Start production', html, re.S)

    before = stock(app, materials["caco3"])
    response = client.post(f"/manufacturer/production/{batch['id']}/start")
    assert response.status_code == 302
    assert "not enough raw material" in flashes(client).lower()
    assert batch_row(app, batch["id"])["status"] == "PLANNED"
    assert stock(app, materials["caco3"]) == before


def test_start_and_complete_through_the_pages_update_stock_once(app, client, maker):
    product, materials, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, 100)
    before = {key: stock(app, m) for key, m in materials.items()}

    assert client.post(f"/manufacturer/production/{batch['id']}/start").status_code == 302
    assert batch_row(app, batch["id"])["status"] == "IN_PROGRESS"
    html = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Complete production" in html
    assert "Save consumption only" not in html and "Update progress" not in html

    lines = qall(app, "SELECT raw_material_id, planned_quantity FROM production_consumption "
                      "WHERE batch_id = %s", (batch["id"],))
    form = {f"actual_{l['raw_material_id']}": str(l["planned_quantity"]) for l in lines}
    form.update(action="complete", produced_quantity="100", note="Filled on line 2")
    assert client.post(f"/manufacturer/production/{batch['id']}/consumption",
                       data=form).status_code == 302
    done = batch_row(app, batch["id"])
    assert done["status"] == "COMPLETED" and done["completed_at"] is not None
    assert Decimal(done["actual_quantity"]) == Decimal("100")
    # Raw materials deducted by exactly the planned (= actual) quantities.
    used = {l["raw_material_id"]: Decimal(l["planned_quantity"]) for l in lines}
    for key, material in materials.items():
        assert Decimal(stock(app, material)) == Decimal(before[key]) - used[material["id"]]
    # Nothing is saleable until quality approval; then the paint is packed.
    assert q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory WHERE batch_id = %s",
              (batch["id"],))["n"] == 0
    approve_quality(client, batch["id"])
    stock_buckets(client)
    pack_in_buckets(client, batch["id"], [{"pack_size": "20 L", "packs": 4},
                                          {"pack_size": "10 L", "packs": 2}])
    # Finished paint stock increased.
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 4
    assert lot(app, batch["id"], "10 L")["quantity_available"] == 2
    deductions = q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE batch_id = %s "
                         "AND movement_type = 'PRODUCTION_CONSUMPTION'", (batch["id"],))["n"]
    assert deductions == 5

    # Completing again changes nothing.
    client.post(f"/manufacturer/production/{batch['id']}/consumption", data=form)
    assert "completed" in flashes(client).lower() or "in progress" in flashes(client).lower()
    for key, material in materials.items():
        assert Decimal(stock(app, material)) == Decimal(before[key]) - used[material["id"]]
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions WHERE batch_id = %s "
                   "AND movement_type = 'PRODUCTION_CONSUMPTION'", (batch["id"],))["n"] == 5
    assert lot(app, batch["id"], "20 L")["quantity_produced"] == 4


def test_history_lists_batches_and_planned_includes_old_drafts(app, client, maker):
    product, _, formulation = setup_recipe(client)
    draft = new_batch(client, product, formulation, 10, status="DRAFT")
    planned = new_batch(client, product, formulation, 20)
    done = run_batch(client, product, formulation, 10, [{"pack_size": "10 L", "packs": 1}])

    html = page(client, "/manufacturer/production")
    headings = re.findall(r"<th[^>]*>([^<]+)</th>", html)
    assert headings == ["Batch number", "Paint product", "Quantity", "Production date",
                        "Status", "Responsible"]
    assert "Draft" not in html
    name = q1(app, "SELECT full_name FROM users WHERE id = %s", (maker["id"],))["full_name"]
    assert name in html

    planned_list = page(client, "/manufacturer/production?status=PLANNED")
    assert draft["batch_code"] in planned_list and planned["batch_code"] in planned_list
    assert done["batch_code"] not in planned_list
    completed_list = page(client, "/manufacturer/production?status=COMPLETED")
    assert done["batch_code"] in completed_list and draft["batch_code"] not in completed_list
    # A draft is still stored as DRAFT (records are not rewritten) but shown as Planned.
    assert batch_row(app, draft["id"])["status"] == "DRAFT"
    assert "Planned" in page(client, f"/manufacturer/production/{draft['id']}")


def test_editing_a_batch_keeps_its_existing_start_date(app, client, maker):
    product, _, formulation = setup_recipe(client)
    batch = new_batch(client, product, formulation, 10, planned_start_date="2030-01-15")
    response = client.post(f"/manufacturer/production/{batch['id']}/edit", data={
        "product_id": product["id"], "formulation_id": formulation["id"],
        "planned_quantity": "30", "unit": "L", "action": "save"})
    assert response.status_code == 302
    row = batch_row(app, batch["id"])
    assert Decimal(row["planned_quantity"]) == Decimal("30")
    assert row["planned_start_date"].isoformat() == "2030-01-15"


def test_qr_paint_passport_from_the_batch_page(app, client, maker):
    params = standard_parameters(client)
    product, _, batch = completed_batch(client)
    url = f"/manufacturer/production/{batch['id']}"
    assert "Start quality approval" in page(client, url)

    test = start_test(client, batch)
    assert "Continue quality approval" in page(client, url)
    submit(client, test, params, GOOD)
    html = page(client, url)
    assert "Pack this batch" in html and "Generate QR code" not in html  # packed first
    pack(client, batch)
    html = page(client, url)
    assert "Generate QR code" in html and "Quality approved" in html

    response = client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]})
    assert response.status_code == 302
    passport = q1(app, "SELECT * FROM digital_product_passports WHERE batch_id = %s",
                  (batch["id"],))
    html = page(client, url)
    assert passport["passport_code"] in html and "Download" in html
    assert f"/manufacturer/passports/{passport['passport_code']}/qr.svg" in html
    qr = client.get(f"/manufacturer/passports/{passport['passport_code']}/qr.svg")
    assert qr.status_code == 200 and qr.mimetype == "image/svg+xml"

    # Generating again does not create a second QR for the same batch.
    client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]})
    assert q1(app, "SELECT COUNT(*) AS n FROM digital_product_passports WHERE batch_id = %s",
              (batch["id"],))["n"] == 1

    # The QR code opens a simple public batch information page.
    public = app.test_client().get(f"/verify/{passport['verify_token']}")
    text = public.get_data(as_text=True)
    assert public.status_code == 200
    for value in (product["product_name"], batch["batch_code"], "Manufacturing date",
                  "Quantity produced", "Quality approved", "Manufacturer"):
        assert value in text
    assert "Quality test results" not in text and "Formulation" not in text


def test_each_completed_batch_gets_its_own_qr_code(app, client, maker):
    params = standard_parameters(client)
    product, formulation, first = completed_batch(client)
    second = run_batch(client, product, formulation, 10, [{"pack_size": "10 L", "packs": 1}],
                       pack=False)
    codes = []
    stock_buckets(client)
    for batch, packs in ((first, [{"pack_size": "20 L", "packs": 5}]),
                         (second, [{"pack_size": "10 L", "packs": 1}])):
        submit(client, start_test(client, batch), params, GOOD)
        pack_in_buckets(client, batch["id"], packs)
        client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]})
        codes.append(q1(app, "SELECT passport_code, verify_token FROM digital_product_passports "
                             "WHERE batch_id = %s", (batch["id"],)))
    assert codes[0]["passport_code"] != codes[1]["passport_code"]
    assert codes[0]["verify_token"] != codes[1]["verify_token"]


def test_failed_batch_cannot_get_a_qr_code(app, client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    submit(client, start_test(client, batch), params, {**GOOD, "visc": 999})
    html = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Quality rejected" in html and "Generate QR code" not in html
    client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]})
    assert q1(app, "SELECT COUNT(*) AS n FROM digital_product_passports WHERE batch_id = %s",
              (batch["id"],))["n"] == 0


def test_production_menu_has_no_costs_link(client, maker):
    html = page(client, "/manufacturer/production")
    assert 'href="/manufacturer/costs"' not in html
    # The cost records and pages still exist.
    assert client.get("/manufacturer/costs").status_code == 200


# =========================================================================================
# Stage 6 - Orders
# =========================================================================================
def test_manufacturer_order_flow_through_the_pages(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 3)])
    url = f"/orders/{order['order_number']}"
    html = page(client, url)
    assert "Accept and reserve stock" in html and "Order placed" in html

    client.post(f"{url}/accept")
    assert order_status(app, order) == "STOCK_RESERVED"
    reserved = lot(app, batch["id"], "20 L")
    assert (reserved["quantity_available"], reserved["quantity_reserved"]) == (1, 3)
    html = page(client, url)
    assert ">Accepted<" in html and "Stock reserved" not in html.split("Status history")[0]
    assert "Start processing" in html

    client.post(f"{url}/process")
    assert order_status(app, order) == "PROCESSING"
    html = page(client, url)
    assert "Dispatch order" in html and 'name="status" value="DISPATCHED"' in html

    # The transporter is required to dispatch.
    client.post(f"{url}/dispatch", data={"status": "DISPATCHED", "transporter_name": ""})
    assert "transporter" in flashes(client).lower()
    assert order_status(app, order) == "PROCESSING"
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 3

    client.post(f"{url}/dispatch", data={"status": "DISPATCHED", "transporter_name": "VRL"})
    assert order_status(app, order) == "DISPATCHED"
    shipped = lot(app, batch["id"], "20 L")
    assert (shipped["quantity_available"], shipped["quantity_reserved"],
            shipped["quantity_dispatched"]) == (1, 0, 3)
    assert "Mark as delivered" in page(client, url)

    client.post(f"{url}/dispatch/update", data={"status": "DELIVERED"})
    assert order_status(app, order) == "DELIVERED"
    received = q1(app, "SELECT SUM(quantity_received) AS n FROM distributor_stock "
                       "WHERE distributor_id = %s", (dist_user["id"],))["n"]
    assert int(received) == 3
    # Dispatching again is impossible: nothing more is deducted.
    client.post(f"{url}/dispatch", data={"status": "DISPATCHED", "transporter_name": "VRL"})
    assert lot(app, batch["id"], "20 L")["quantity_dispatched"] == 3


def test_dealer_order_flow_through_the_pages(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, _ = delivered_to_distributor(app, client, dist, maker, 3)
    dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert product["product_name"] in page(dealer_client, "/dealer/products")
    # The supplier list shows how many products are in stock (not a Python method name).
    order_page = page(dealer_client, "/dealer/place-order")
    assert "(1 item in stock)" in order_page and "built-in method" not in order_page
    maker_page = page(dist, "/distributor/orders/new")
    assert re.search(r"\(\d+ items? in stock\)", maker_page)
    assert "built-in method" not in maker_page

    place(dealer_client, dist_user["id"], [line(product, "20 L", 4)], expected=409)
    order = place(dealer_client, dist_user["id"], [line(product, "20 L", 2)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    assert order_status(app, order) == "DISPATCHED"
    held = q1(app, "SELECT SUM(quantity_available) AS free, SUM(quantity_reserved) AS reserved, "
                   "SUM(quantity_dispatched) AS sent FROM distributor_stock "
                   "WHERE distributor_id = %s", (dist_user["id"],))
    assert (int(held["free"]), int(held["reserved"]), int(held["sent"])) == (1, 0, 2)

    assert "Confirm delivery" in page(dealer_client, url)
    dealer_client.post(f"{url}/confirm-delivery")
    assert order_status(app, order) == "DELIVERED"
    history = page(dealer_client, "/dealer/order-history")
    assert order["order_number"] in history and "Delivered" in history


def test_buyer_cancel_releases_the_reserved_stock(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 2)])
    client.post(f"/orders/{order['order_number']}/accept")
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 2
    # Confirmed orders are cancelled on request, once the supplier approves.
    dist.post(f"/orders/{order['order_number']}/cancel-request", data={"reason": "Not needed"})
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 2
    client.post(f"/orders/{order['order_number']}/cancel-request/approve")
    assert order_status(app, order) == "CANCELLED"
    released = lot(app, batch["id"], "20 L")
    assert (released["quantity_available"], released["quantity_reserved"]) == (4, 0)


def test_the_same_stock_cannot_be_reserved_twice(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)  # 4 packs of 20 L
    first = place(dist, maker["id"], [line(product, "20 L", 3)])
    second = place(dist, maker["id"], [line(product, "20 L", 3)])  # placed while 4 were free
    client.post(f"/orders/{first['order_number']}/accept")
    client.post(f"/orders/{second['order_number']}/accept")
    assert order_status(app, first) == "STOCK_RESERVED"
    assert order_status(app, second) == "PENDING"
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 3


def test_order_list_tiles_and_simple_status_filters(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = stocked(client)
    pending = place(dist, maker["id"], [line(product, "4 L", 1)])
    accepted = place(dist, maker["id"], [line(product, "20 L", 1)])
    client.post(f"/orders/{accepted['order_number']}/accept")
    shipped = place(dist, maker["id"], [line(product, "20 L", 1)])
    act(client, shipped, "accept")
    act(client, shipped, "dispatch", status="DISPATCHED", **TRANSPORT)

    html = page(client, "/manufacturer/orders")
    tiles = dict(re.findall(r'cw-tile-label">([^<]+)</span><span class="cw-tile-value">(\d+)',
                            html))
    assert tiles == {"Total orders": "3", "Pending": "1", "Accepted": "1", "Dispatched": "1",
                     "Delivered": "0"}
    for status, expected in (("PENDING", pending), ("ACCEPTED", accepted),
                             ("DISPATCHED", shipped)):
        listed = page(client, f"/manufacturer/orders?status={status}")
        numbers = set(re.findall(r"ORD-\d+-\d{5}", listed))
        assert numbers == {expected["order_number"]}, status
    # The earlier filter keys still work.
    assert len(set(re.findall(r"ORD-\d+-\d{5}",
                              page(client, "/manufacturer/orders?status=ACTIVE")))) == 2
    found = page(client, f"/manufacturer/orders?q={pending['order_number']}")
    assert set(re.findall(r"ORD-\d+-\d{5}", found)) == {pending["order_number"]}
    assert "Expected delivery" not in html


def test_dashboards_show_recent_production_and_orders(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 1)])

    html = page(client, "/dashboard/manufacturer")
    assert "Recent production batches" in html and batch["batch_code"] in html
    assert "Recent orders from dealers" in html and order["order_number"] in html

    html = page(dist, "/dashboard/distributor")
    assert "Recent transactions" in html and order["order_number"] in html

    html = page(dealer_client, "/dashboard/dealer")
    tiles = dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">(\d+)',
                            html))
    assert "Recent orders" in html
    assert tiles.get("Total orders") == "0"  # the customer has placed no order


def test_order_and_production_pages_respect_roles(app, client, maker, distributor, dealer):
    dist, _ = distributor
    dealer_client, _ = dealer
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 1)])
    url = f"/orders/{order['order_number']}"
    # Only the supplier may accept; the dealer is no party to the order.
    assert dealer_client.get(url).status_code == 404
    assert dist.post(f"{url}/accept").status_code in (403, 404)
    assert dealer_client.get("/manufacturer/production").status_code == 403
    assert dist.get(f"/manufacturer/production/{batch['id']}").status_code == 403
    assert order_status(app, order) == "PENDING"

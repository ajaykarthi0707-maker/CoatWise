"""Phase 6 - Order Management and Dispatch Management.

Covers ordering (distributor -> manufacturer, dealer -> distributor), order
acceptance and rejection, stock availability checks, stock reservation and
release, dispatch with a one-time stock deduction, delivery into the
distributor's stock, order tracking and status history, role-based access,
concurrency and database consistency. Run with:
    python -m pytest -v tests/test_phase6.py
"""
import re
import threading
from datetime import date, timedelta
from decimal import Decimal

import pymysql
import pytest

from app import create_app
from database import db
from modules import orders as orders_module
from modules.catalog_common import CatalogError
from tests.conftest import ADMIN_EMAIL, TEST_DB_NAME
from tests.test_phase3 import _sign_in, maker, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import pack_in_buckets, q1, qall, run_batch, setup_recipe
from tests.test_phase5 import GOOD, passed_passport, standard_parameters, start_test, submit

# Premium Interior Emulsion is priced 245.50 per litre (Phase 3 test product).
PRICE_20L = Decimal("4910.00")
PRICE_4L = Decimal("982.00")
WORKFLOW = ["PENDING", "ACCEPTED", "STOCK_RESERVED", "PROCESSING", "READY_FOR_DISPATCH",
            "DISPATCHED", "IN_TRANSIT", "DELIVERED"]
TRANSPORT = {"transporter_name": "VRL Logistics", "transporter_contact": "+91 98450 12345",
             "vehicle_number": "ka01ab1234", "tracking_number": "LR-55120"}


# --- Fixtures and helpers -------------------------------------------------------------------
@pytest.fixture()
def distributor(app, actions):
    other = app.test_client()
    return other, _sign_in(actions, "DISTRIBUTOR", "distributor@example.com", client=other)


@pytest.fixture()
def dealer(app, actions):
    other = app.test_client()
    return other, _sign_in(actions, "DEALER", "dealer@example.com", client=other)


def stocked(client, packaging=None):
    """A completed batch of the maker: 4 packs of 20 L and 5 packs of 4 L."""
    product, materials, formulation = setup_recipe(client)
    for material in materials.values():
        response = client.post("/api/inventory/adjustments", json={
            "raw_material_id": material["id"], "direction": "IN", "quantity": 1000,
            "reason": "Stock for order tests"})
        assert response.status_code in (200, 201), response.get_json()
    batch = run_batch(client, product, formulation, 100, packaging or [
        {"pack_size": "20 L", "packs": 4}, {"pack_size": "4 L", "packs": 5}])
    return product, formulation, batch


def another_batch(client, product, formulation, packaging):
    return run_batch(client, product, formulation, 100, packaging)


def lot(app, batch_id, size):
    return q1(app, "SELECT * FROM finished_goods_inventory WHERE batch_id = %s AND pack_size = %s",
              (batch_id, size))


def place(client, supplier_id, items, expected=201, **extra):
    response = client.post("/api/orders", json={"supplier_id": supplier_id, "items": items,
                                                **extra})
    assert response.status_code == expected, response.get_json()
    body = response.get_json()
    return body["data"] if expected == 201 else body


def line(product, size, quantity):
    return {"product_id": product["id"], "pack_size": size, "quantity": quantity}


def act(client, order, action, expected=200, method="post", **body):
    number = order if isinstance(order, str) else order["order_number"]
    response = getattr(client, method)(f"/api/orders/{number}/{action}", json=body)
    assert response.status_code == expected, response.get_json()
    return response.get_json()


def statuses(app, order):
    return [r["status"] for r in qall(
        app, "SELECT status FROM order_status_history WHERE order_id = %s ORDER BY id",
        (order["id"],))]


def movements(app, **where):
    sql = "SELECT COUNT(*) AS n FROM inventory_transactions WHERE item_type = 'FINISHED_GOOD'"
    params = []
    for column, value in where.items():
        sql += f" AND {column} = %s"
        params.append(value)
    return q1(app, sql, params)["n"]


def accepted_order(client, dist_client, maker_user, product, quantity=3, size="20 L"):
    order = place(dist_client, maker_user["id"], [line(product, size, quantity)])
    return act(client, order, "accept")["data"]


def delivered_to_distributor(app, client, dist_client, maker_user, quantity=3):
    """Run a distributor order from the maker through to delivery."""
    product, formulation, batch = stocked(client)
    order = accepted_order(client, dist_client, maker_user, product, quantity)
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return product, batch, order


# =========================================================================================
# Order creation and stock availability
# =========================================================================================
def test_distributor_sees_manufacturer_stock_and_prices(client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    suppliers = dist.get("/api/orders/suppliers").get_json()["data"]
    assert [(s["id"], s["items"]) for s in suppliers] == [(maker["id"], 2)]

    items = dist.get(f"/api/orders/catalogue?supplier_id={maker['id']}").get_json()["data"]
    by_size = {i["pack_size"]: i for i in items}
    assert by_size["20 L"]["free"] == 4 and by_size["4 L"]["free"] == 5
    assert Decimal(str(by_size["20 L"]["price"])) == PRICE_20L
    assert Decimal(str(by_size["4 L"]["price"])) == PRICE_4L
    assert by_size["20 L"]["product_name"] == product["product_name"]


def test_place_order_creates_pending_order_without_reserving_stock(app, client, maker,
                                                                    distributor):
    dist, dist_user = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 3), line(product, "4 L", 2)],
                  notes="Deliver before Diwali")

    assert order["status"] == "PENDING"
    assert order["order_number"] == f"ORD-{maker['id']:03d}-00001"
    assert order["buyer_id"] == dist_user["id"] and order["supplier_id"] == maker["id"]
    assert order["order_type"] == "DISTRIBUTOR_PURCHASE"
    assert Decimal(str(order["total_amount"])) == 3 * PRICE_20L + 2 * PRICE_4L
    assert [(i["pack_size"], i["quantity"]) for i in order["items"]] == [("20 L", 3), ("4 L", 2)]
    assert order["delivery_address"] == "12 Industrial Estate, Pune"  # buyer's address
    assert order["buyer_notes"] == "Deliver before Diwali"
    assert order["allocations"] == [] and order["dispatch"] is None
    assert statuses(app, order) == ["PENDING"]
    # Nothing is reserved until the manufacturer accepts.
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 4
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 0

    second = place(dist, maker["id"], [line(product, "4 L", 1)])
    assert second["order_number"] == f"ORD-{maker['id']:03d}-00002"


@pytest.mark.parametrize("items, extra, field", [
    ([], {}, "items"),
    ([{"quantity": 0}], {}, "items"),
    ("not a list", {}, "items"),
    (None, {"supplier_id": None}, "supplier_id"),
    ("NEGATIVE", {}, "items"),
    ("FRACTION", {}, "items"),
    ("DUPLICATE", {}, "items"),
    ("OK", {"requested_delivery_date": "2020-01-01"}, "requested_delivery_date"),
    ("OK", {"requested_delivery_date": "next week"}, "requested_delivery_date"),
    ("OK", {"notes": "x" * 501}, "notes"),
])
def test_invalid_orders_are_rejected(app, client, maker, distributor, items, extra, field):
    dist, _ = distributor
    product, _, _ = stocked(client)
    samples = {
        "NEGATIVE": [line(product, "20 L", -2)],
        "FRACTION": [line(product, "20 L", "1.5")],
        "DUPLICATE": [line(product, "20 L", 1), line(product, "20 L", 2)],
        "OK": [line(product, "20 L", 1)],
    }
    payload = {"supplier_id": maker["id"],
               "items": samples.get(items, items) if isinstance(items, str) else items, **extra}
    response = dist.post("/api/orders", json=payload)
    assert response.status_code == 400, response.get_json()
    assert field in response.get_json()["error"]["fields"]
    assert q1(app, "SELECT COUNT(*) AS n FROM orders")["n"] == 0


def test_orders_beyond_free_stock_or_for_unknown_items_are_rejected(app, client, maker,
                                                                     distributor, dealer):
    dist, _ = distributor
    dealer_client, dealer_user = dealer
    product, _, _ = stocked(client)
    body = place(dist, maker["id"], [line(product, "20 L", 5)], expected=409)
    assert "Only 4 pack(s)" in body["error"]["message"]
    body = place(dist, maker["id"], [line(product, "10 L", 1)], expected=409)
    assert "no free stock" in body["error"]["message"]
    body = place(dist, maker["id"], [{"product_id": 999999, "pack_size": "20 L",
                                      "quantity": 1}], expected=409)
    # A dealer account is not a manufacturer; neither is an unknown id.
    for supplier_id in (dealer_user["id"], 999999):
        body = place(dist, supplier_id, [line(product, "20 L", 1)], expected=400)
        assert "supplier_id" in body["error"]["fields"]
    assert q1(app, "SELECT COUNT(*) AS n FROM orders")["n"] == 0


def test_unapproved_manufacturer_cannot_receive_orders(app, client, maker, distributor, actions):
    dist, _ = distributor
    product, _, _ = stocked(client)
    actions.set_status("maker@example.com", "INACTIVE")
    body = place(dist, maker["id"], [line(product, "20 L", 1)], expected=400)
    assert "approved manufacturer" in body["error"]["message"]


def test_failed_quality_batches_are_never_offered(app, client, maker, distributor):
    dist, _ = distributor
    params = standard_parameters(client)
    product, formulation, good = stocked(client)
    bad = run_batch(client, product, formulation, 100, pack=False)  # Pending Quality Test
    # Not packable before its test is approved ...
    pack_in_buckets(client, bad["id"], [{"pack_size": "20 L", "packs": 5}], expected=409)
    test = start_test(client, bad)
    result = submit(client, test, params, {**GOOD, "visc": 1000})["data"]
    assert result["status"] == "FAILED"
    # ... and never once it is rejected: no stock of it can exist to sell.
    pack_in_buckets(client, bad["id"], [{"pack_size": "20 L", "packs": 5}], expected=409)
    assert lot(app, bad["id"], "20 L") is None

    items = dist.get(f"/api/orders/catalogue?supplier_id={maker['id']}").get_json()["data"]
    assert {i["pack_size"]: i["free"] for i in items} == {"20 L": 4, "4 L": 5}
    place(dist, maker["id"], [line(product, "20 L", 5)], expected=409)
    order = place(dist, maker["id"], [line(product, "20 L", 4)])
    act(client, order, "accept")
    assert lot(app, good["id"], "20 L")["quantity_reserved"] == 4


def test_recalled_batches_are_never_sold(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    batch, _, passport = passed_passport(client)  # 5 packs of 20 L, passport issued
    product = {"id": batch["product_id"]}
    pending = place(dist, maker["id"], [line(product, "20 L", 2)])
    delivered = accepted_order(client, dist, maker, product, 2)
    act(client, delivered, "dispatch", status="DELIVERED", **TRANSPORT)
    assert dealer_client.get("/api/orders/catalogue").get_json()["data"][0]["free"] == 2

    response = client.post(f"/api/passports/{passport['passport_code']}/revoke",
                           json={"reason": "Recall: colour drift"})
    assert response.status_code == 200, response.get_json()
    # Neither the manufacturer's remaining packs nor the distributor's are offered...
    assert dist.get(f"/api/orders/catalogue?supplier_id={maker['id']}").get_json()["data"] == []
    assert dealer_client.get("/api/orders/catalogue").get_json()["data"] == []
    place(dealer_client, dist_user["id"], [line(product, "20 L", 1)], expected=409)
    # ...nor reserved for an order placed before the recall.
    body = act(client, pending, "accept", expected=409)
    assert "0 pack(s) free" in body["error"]["message"]
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 0


# =========================================================================================
# Acceptance, rejection and stock reservation
# =========================================================================================
def test_accept_reserves_stock(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 3), line(product, "4 L", 2)])
    data = act(client, order, "accept")["data"]

    assert data["status"] == "STOCK_RESERVED" and data["accepted_at"]
    assert statuses(app, order) == ["PENDING", "ACCEPTED", "STOCK_RESERVED"]
    big, small = lot(app, batch["id"], "20 L"), lot(app, batch["id"], "4 L")
    # Free stock = on hand - committed.
    assert (big["quantity_available"], big["quantity_reserved"]) == (1, 3)
    assert (small["quantity_available"], small["quantity_reserved"]) == (3, 2)
    assert [(a["pack_size"], a["quantity"], a["status"]) for a in data["allocations"]] == [
        ("20 L", 3, "RESERVED"), ("4 L", 2, "RESERVED")]
    assert all(a["batch_code"] == batch["batch_code"] for a in data["allocations"])
    assert movements(app, movement_type="RESERVATION") == 2
    reservation = q1(app, "SELECT * FROM inventory_transactions WHERE movement_type = "
                          "'RESERVATION' AND finished_good_id = %s", (big["id"],))
    assert reservation["quantity_change"] == Decimal("-3.000")
    assert reservation["reason"] == f"Order {order['order_number']}"
    assert reservation["performed_by"] == maker["id"]
    # The manufacturer's finished goods summary shows the committed stock.
    html = client.get("/manufacturer/inventory/finished-goods").get_data(as_text=True)
    assert "Reserved" in html


def test_accept_uses_oldest_stock_first_across_batches(app, client, maker, distributor):
    dist, _ = distributor
    product, formulation, first = stocked(client, [{"pack_size": "20 L", "packs": 2},
                                                   {"pack_size": "4 L", "packs": 15}])
    second = another_batch(client, product, formulation, [{"pack_size": "20 L", "packs": 5}])
    order = place(dist, maker["id"], [line(product, "20 L", 4)])
    data = act(client, order, "accept")["data"]
    assert [(a["batch_code"], a["quantity"]) for a in data["allocations"]] == [
        (first["batch_code"], 2), (second["batch_code"], 2)]
    assert lot(app, first["id"], "20 L")["quantity_available"] == 0
    assert lot(app, second["id"], "20 L")["quantity_available"] == 3


def test_duplicate_acceptance_does_not_reserve_twice(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = accepted_order(client, dist, maker, product)
    body = act(client, order, "accept", expected=409)
    assert "only pending orders can be accepted" in body["error"]["message"]
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 3
    assert movements(app, movement_type="RESERVATION") == 1
    assert q1(app, "SELECT COUNT(*) AS n FROM order_allocations")["n"] == 1


def test_accept_with_insufficient_free_stock_reserves_nothing(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    first = place(dist, maker["id"], [line(product, "20 L", 3)])
    second = place(dist, maker["id"], [line(product, "4 L", 1), line(product, "20 L", 3)])
    act(client, first, "accept")
    body = act(client, second, "accept", expected=409)
    assert "Not enough free stock" in body["error"]["message"]
    assert "1 pack(s) free, 3 ordered" in body["error"]["message"]
    # All lines or none: the 4 L line was rolled back too.
    assert lot(app, batch["id"], "4 L")["quantity_reserved"] == 0
    assert q1(app, "SELECT status FROM orders WHERE id = %s", (second["id"],))["status"] == "PENDING"
    assert q1(app, "SELECT COUNT(*) AS n FROM order_allocations WHERE order_id = %s",
              (second["id"],))["n"] == 0


def test_reject_releases_reserved_stock(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = accepted_order(client, dist, maker, product)
    act(client, order, "reject", expected=400)  # a reason is required
    data = act(client, order, "reject", reason="Out of delivery area")["data"]

    assert data["status"] == "REJECTED" and data["closed_reason"] == "Out of delivery area"
    assert statuses(app, order)[-1] == "REJECTED"
    big = lot(app, batch["id"], "20 L")
    assert (big["quantity_available"], big["quantity_reserved"]) == (4, 0)
    assert [a["status"] for a in data["allocations"]] == ["RELEASED"]
    assert movements(app, movement_type="RESERVATION_RELEASE") == 1
    # Closed orders cannot be accepted, rejected again or cancelled.
    act(client, order, "accept", expected=409)
    act(client, order, "reject", expected=409, reason="Again")
    act(dist, order, "cancel", expected=409)
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 4


def test_reject_a_pending_order(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 1)])
    data = act(client, order, "reject", reason="Price under review")["data"]
    assert data["status"] == "REJECTED" and statuses(app, order) == ["PENDING", "REJECTED"]
    assert movements(app, movement_type="RESERVATION_RELEASE") == 0
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 4


def test_buyer_cancels_eligible_orders_only(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    pending = place(dist, maker["id"], [line(product, "4 L", 1)])
    assert act(dist, pending, "cancel", reason="Ordered by mistake")["data"]["status"] == "CANCELLED"

    # A confirmed order is no longer cancelled directly: the buyer requests it and
    # the reserved stock is released only when the supplier approves.
    reserved = accepted_order(client, dist, maker, product, 2)
    body = act(dist, reserved, "cancel", expected=409)
    assert "cannot be cancelled" in body["error"]["message"]
    act(dist, reserved, "cancel-request", reason="Ordered twice")
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 2
    data = act(client, reserved, "cancel-request/approve")["data"]
    assert data["status"] == "CANCELLED" and data["closed_reason"].startswith("Cancelled on request")
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 0

    processing = accepted_order(client, dist, maker, product, 1)
    act(client, processing, "process")
    body = act(dist, processing, "cancel", expected=409)
    assert "cannot be cancelled" in body["error"]["message"]
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 1
    # The supplier may still reject it before dispatch, which releases the stock.
    act(client, processing, "reject", reason="Tanker unavailable")
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 0


# =========================================================================================
# Dispatch and inventory deduction
# =========================================================================================
def test_dispatch_deducts_reserved_stock_exactly_once(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = accepted_order(client, dist, maker, product)
    data = act(client, order, "dispatch", **TRANSPORT,
               expected_delivery_date=(date.today() + timedelta(days=3)).isoformat())["data"]
    dispatch = data["dispatch"]
    assert dispatch["dispatch_number"] == f"DSP-{maker['id']:03d}-00001"
    assert dispatch["status"] == "PENDING" and data["status"] == "PROCESSING"
    assert dispatch["vehicle_number"] == "KA01AB1234"
    assert q1(app, "SELECT quantity FROM dispatch_items WHERE dispatch_id = %s",
              (dispatch["id"],))["quantity"] == 3
    act(client, order, "dispatch", expected=409)  # one dispatch per order

    data = act(client, order, "dispatch", method="put", status="READY_FOR_DISPATCH")["data"]
    assert data["status"] == "READY_FOR_DISPATCH"
    assert lot(app, batch["id"], "20 L")["quantity_reserved"] == 3  # nothing deducted yet

    data = act(client, order, "dispatch", method="put", status="DISPATCHED")["data"]
    assert data["status"] == "DISPATCHED" and data["dispatch"]["dispatch_date"] == date.today().isoformat()
    big = lot(app, batch["id"], "20 L")
    assert (big["quantity_available"], big["quantity_reserved"],
            big["quantity_dispatched"]) == (1, 0, 3)
    assert big["quantity_produced"] == 4
    assert [a["status"] for a in data["allocations"]] == ["DISPATCHED"]
    assert movements(app, movement_type="DISPATCH") == 1

    # Asking again only saves details; going back is refused. Stock moves once.
    act(client, order, "dispatch", method="put", status="DISPATCHED", tracking_number="LR-1")
    act(client, order, "dispatch", method="put", expected=409, status="READY_FOR_DISPATCH")
    assert movements(app, movement_type="DISPATCH") == 1
    assert lot(app, batch["id"], "20 L")["quantity_dispatched"] == 3
    assert q1(app, "SELECT tracking_number FROM dispatches WHERE id = %s",
              (dispatch["id"],))["tracking_number"] == "LR-1"
    # Dispatched orders can no longer be rejected or cancelled.
    act(client, order, "reject", expected=409, reason="Too late")
    act(dist, order, "cancel", expected=409)


def test_dispatch_rules(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    pending = place(dist, maker["id"], [line(product, "4 L", 1)])
    act(client, pending, "dispatch", expected=409, **TRANSPORT)  # not accepted yet

    order = accepted_order(client, dist, maker, product)
    act(client, order, "dispatch", method="put", expected=409, status="DISPATCHED")  # no record
    act(client, order, "dispatch")
    body = act(client, order, "dispatch", method="put", expected=400, status="DISPATCHED")
    assert "transporter" in body["error"]["fields"]["transporter_name"].lower()
    body = act(client, order, "dispatch", method="put", expected=400, status="SHIPPED")
    assert "status" in body["error"]["fields"]
    body = act(client, order, "dispatch", method="put", expected=400,
               dispatch_date="2026-06-10", expected_delivery_date="2026-06-01")
    assert "expected_delivery_date" in body["error"]["fields"]
    body = act(client, order, "dispatch", method="put", expected=400,
               transporter_contact="call me")
    assert "transporter_contact" in body["error"]["fields"]
    assert lot(app, batch["id"], "20 L")["quantity_dispatched"] == 0


def test_full_workflow_tracking_and_delivery_to_distributor_stock(app, client, maker,
                                                                   distributor):
    dist, dist_user = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 3)])
    act(client, order, "accept")
    act(client, order, "process")
    act(client, order, "dispatch", status="READY_FOR_DISPATCH", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DISPATCHED")
    act(client, order, "dispatch", method="put", status="IN_TRANSIT")
    data = act(client, order, "dispatch", method="put", status="DELIVERED")["data"]

    assert data["status"] == "DELIVERED" and data["delivered_at"]
    assert data["dispatch"]["status"] == "DELIVERED" and data["dispatch"]["delivered_at"]
    # Every workflow step is recorded, in order ("Dispatch created" is noted
    # as a second Processing entry because the order was already processing).
    assert list(dict.fromkeys(statuses(app, order))) == WORKFLOW
    assert statuses(app, order).count("PROCESSING") == 2
    assert all(step["state"] == "done" for step in data["tracking"])
    act(client, order, "dispatch", method="put", expected=409, status="DELIVERED")

    # The distributor now holds the packs, traceable to the batch.
    stock = q1(app, "SELECT * FROM distributor_stock WHERE distributor_id = %s",
               (dist_user["id"],))
    assert (stock["quantity_received"], stock["quantity_available"]) == (3, 3)
    assert stock["batch_id"] == batch["id"] and stock["pack_size"] == "20 L"
    assert stock["purchase_price"] == PRICE_20L == stock["selling_price"]
    receipt = q1(app, "SELECT * FROM distributor_stock_movements WHERE stock_id = %s",
                 (stock["id"],))
    assert receipt["movement_type"] == "RECEIPT" and receipt["quantity_change"] == 3
    assert receipt["order_id"] == order["id"] and receipt["balance_after"] == 3
    # The manufacturer's own stock no longer contains them.
    assert lot(app, batch["id"], "20 L")["quantity_dispatched"] == 3


def test_buyer_confirms_delivery_once(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, _ = stocked(client)
    order = accepted_order(client, dist, maker, product, 2)
    act(dist, order, "confirm-delivery", expected=409)  # not dispatched yet
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    assert act(dist, order, "confirm-delivery")["data"]["status"] == "DELIVERED"
    act(dist, order, "confirm-delivery", expected=409)
    act(client, order, "dispatch", method="put", expected=409, status="DELIVERED")
    assert q1(app, "SELECT SUM(quantity_received) AS n FROM distributor_stock WHERE "
                   "distributor_id = %s", (dist_user["id"],))["n"] == 2


# =========================================================================================
# Dealer orders from a distributor's stock
# =========================================================================================
def test_dealer_orders_from_distributor_stock(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, dealer_user = dealer
    product, batch, _ = delivered_to_distributor(app, client, dist, maker)

    response = dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert response.status_code == 200, response.get_json()
    items = dealer_client.get("/api/orders/catalogue").get_json()["data"]
    assert [(i["supplier_id"], i["pack_size"], i["free"], i["price"]) for i in items] == [
        (dist_user["id"], "20 L", 3, 5400.0)]

    place(dealer_client, dist_user["id"], [line(product, "20 L", 4)], expected=409)
    order = place(dealer_client, dist_user["id"], [line(product, "20 L", 2)])
    assert order["order_type"] == "DEALER_PURCHASE"
    assert order["order_number"] == f"ORD-{dist_user['id']:03d}-00001"
    assert Decimal(str(order["total_amount"])) == Decimal("10800.00")

    act(client, order, "accept", expected=404)  # the manufacturer is not a party to it
    data = act(dist, order, "accept")["data"]
    assert data["allocations"][0]["batch_code"] == batch["batch_code"]
    stock = q1(app, "SELECT * FROM distributor_stock WHERE distributor_id = %s",
               (dist_user["id"],))
    assert (stock["quantity_available"], stock["quantity_reserved"]) == (1, 2)

    act(dist, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    stock = q1(app, "SELECT * FROM distributor_stock WHERE id = %s", (stock["id"],))
    assert (stock["quantity_available"], stock["quantity_reserved"],
            stock["quantity_dispatched"]) == (1, 0, 2)
    assert act(dealer_client, order, "confirm-delivery")["data"]["status"] == "DELIVERED"
    kinds = [r["movement_type"] for r in qall(
        app, "SELECT movement_type FROM distributor_stock_movements WHERE stock_id = %s "
             "ORDER BY id", (stock["id"],))]
    assert kinds == ["RECEIPT", "RESERVATION", "DISPATCH"]
    # Free stock offered to dealers follows.
    items = dealer_client.get("/api/orders/catalogue").get_json()["data"]
    assert items[0]["free"] == 1


def test_dealer_order_rejected_or_cancelled_releases_distributor_stock(app, client, maker,
                                                                        distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, _ = delivered_to_distributor(app, client, dist, maker)
    first = place(dealer_client, dist_user["id"], [line(product, "20 L", 2)])
    act(dist, first, "accept")
    act(dist, first, "reject", reason="Shop closed")
    second = place(dealer_client, dist_user["id"], [line(product, "20 L", 3)])
    act(dist, second, "accept")
    act(dealer_client, second, "cancel-request", reason="Not needed")
    act(dist, second, "cancel-request/approve")
    stock = q1(app, "SELECT * FROM distributor_stock WHERE distributor_id = %s",
               (dist_user["id"],))
    assert (stock["quantity_available"], stock["quantity_reserved"]) == (3, 0)
    assert q1(app, "SELECT COUNT(*) AS n FROM distributor_stock_movements "
                   "WHERE movement_type = 'RESERVATION_RELEASE'")["n"] == 2


def test_distributor_price_validation(client, maker, distributor):
    dist, _ = distributor
    product, _, _ = delivered_to_distributor(dist.application, client, dist, maker)
    for body, field in (({"product_id": product["id"], "pack_size": "20 L",
                          "selling_price": "-1"}, "selling_price"),
                        ({"product_id": "x", "pack_size": "20 L", "selling_price": "1"},
                         "product_id")):
        response = dist.put("/api/distributor/stock/price", json=body)
        assert response.status_code == 400 and field in response.get_json()["error"]["fields"]
    response = dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "4 L", "selling_price": "10"})
    assert response.status_code == 404


# =========================================================================================
# Order tracking pages
# =========================================================================================
def test_order_pages_through_the_full_workflow(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)

    page = dist.get(f"/distributor/orders/new?supplier_id={maker['id']}")
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and product["product_name"] in html and "₹4,910.00" in html
    response = dist.post("/distributor/orders/new", data={
        "supplier_id": maker["id"], "product_id": [product["id"], product["id"]],
        "pack_size": ["20 L", "4 L"], "quantity": ["2", ""],
        "requested_delivery_date": (date.today() + timedelta(days=7)).isoformat()})
    assert response.status_code == 302
    order = q1(app, "SELECT * FROM orders")
    number = order["order_number"]
    assert response.headers["Location"].endswith(f"/orders/{number}")

    html = client.get("/manufacturer/orders").get_data(as_text=True)
    assert number in html and "Pending" in html
    html = client.get(f"/orders/{number}").get_data(as_text=True)
    assert "Accept and reserve stock" in html and "Order tracking" in html

    assert client.post(f"/orders/{number}/accept").status_code == 302
    html = client.get(f"/orders/{number}").get_data(as_text=True)
    # Stage 6: the reserved order shows as Accepted with one next step.
    assert ">Accepted<" in html and batch["batch_code"] in html and "Start processing" in html
    assert client.post(f"/orders/{number}/dispatch", data={
        **TRANSPORT, "status": "READY_FOR_DISPATCH"}).status_code == 302
    assert client.post(f"/orders/{number}/dispatch/update", data={
        "status": "DISPATCHED"}).status_code == 302
    html = client.get("/manufacturer/dispatches").get_data(as_text=True)
    assert "DSP-" in html and "VRL Logistics" in html and "LR-55120" in html

    html = dist.get("/distributor/orders?view=purchases").get_data(as_text=True)
    assert number in html and "Dispatched" in html
    assert "DSP-" in dist.get(f"/orders/{number}").get_data(as_text=True)  # Stage 6: on the order
    html = dist.get("/distributor/deliveries").get_data(as_text=True)
    assert "On the way to you" in html and number in html
    html = dist.get(f"/orders/{number}").get_data(as_text=True)
    assert "Confirm delivery" in html and "VRL Logistics" in html
    assert dist.post(f"/orders/{number}/confirm-delivery").status_code == 302
    assert q1(app, "SELECT status FROM orders")["status"] == "DELIVERED"

    html = dist.get("/distributor/inventory").get_data(as_text=True)
    assert product["product_name"] in html and batch["batch_code"] in html
    assert "Received from manufacturer" in html


def test_reject_and_cancel_through_the_pages(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    first = place(dist, maker["id"], [line(product, "20 L", 1)])
    response = client.post(f"/orders/{first['order_number']}/reject", data={"reason": ""},
                           follow_redirects=True)
    assert b"Enter the reason" in response.data
    client.post(f"/orders/{first['order_number']}/reject", data={"reason": "No stock for you"})
    assert q1(app, "SELECT status FROM orders WHERE id = %s", (first["id"],))["status"] == "REJECTED"

    second = place(dist, maker["id"], [line(product, "20 L", 1)])
    client.post(f"/orders/{second['order_number']}/accept")
    response = dist.post(f"/orders/{second['order_number']}/cancel-request",
                         data={"reason": "Changed plan"}, follow_redirects=True)
    assert b"cancellation request" in response.data
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 3   # still reserved
    response = client.post(f"/orders/{second['order_number']}/cancel-request/approve",
                           follow_redirects=True)
    assert b"was cancelled" in response.data
    assert lot(app, batch["id"], "20 L")["quantity_available"] == 4


def test_dealer_pages(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, _ = delivered_to_distributor(app, client, dist, maker)

    html = dealer_client.get("/dealer/products").get_data(as_text=True)
    assert product["product_name"] in html and "Order" in html
    html = dealer_client.get(f"/dealer/place-order?supplier_id={dist_user['id']}").get_data(as_text=True)
    assert "Packs to order" in html
    response = dealer_client.post("/dealer/place-order", data={
        "supplier_id": dist_user["id"], "product_id": product["id"], "pack_size": "20 L",
        "quantity": "9"})
    assert response.status_code == 400 and b"are available" in response.data
    response = dealer_client.post("/dealer/place-order", data={
        "supplier_id": dist_user["id"], "product_id": product["id"], "pack_size": "20 L",
        "quantity": "1"})
    assert response.status_code == 302
    html = dealer_client.get("/dealer/order-history").get_data(as_text=True)
    assert "ORD-" in html and "Pending" in html
    html = dist.get("/distributor/orders").get_data(as_text=True)
    assert "ORD-" in html and "Orders from customers" in html


def test_dashboards_count_orders(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, _ = delivered_to_distributor(app, client, dist, maker)
    place(dist, maker["id"], [line(product, "4 L", 1)])
    place(dealer_client, dist_user["id"], [line(product, "20 L", 1)])

    def figures(c, path):
        html = c.get(path).get_data(as_text=True)
        return dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">([^<]+)<',
                               html))

    # The distributor's first order was delivered; its second one is pending.
    assert figures(client, "/dashboard/manufacturer")["Orders awaiting decision"] == "1"
    dist_figures = figures(dist, "/dashboard/distributor")
    assert dist_figures["New customer orders"] == "1"
    assert dist_figures["Orders from manufacturers"] == "1"
    assert dist_figures["Customer orders to deliver"] == "0"
    dealer_figures = figures(dealer_client, "/dashboard/dealer")
    assert (dealer_figures["Total orders"], dealer_figures["Pending orders"],
            dealer_figures["Orders on the way"], dealer_figures["Delivered"]) == ("1", "1", "0", "0")


# =========================================================================================
# Admin monitoring
# =========================================================================================
def test_admin_monitors_all_orders_read_only(app, client, maker, distributor, actions):
    dist, _ = distributor
    product, _, _ = stocked(client)
    pending = place(dist, maker["id"], [line(product, "4 L", 1)])
    rejected = place(dist, maker["id"], [line(product, "4 L", 1)])
    act(client, rejected, "reject", reason="No")
    accepted = accepted_order(client, dist, maker, product, 1)

    admin = app.test_client()
    actions.create_admin()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=admin).status_code == 302
    html = admin.get("/admin/orders").get_data(as_text=True)
    for order in (pending, rejected, accepted):
        assert order["order_number"] in html
    assert "Order activity" in html and "Orders &amp; Dispatch" in html
    html = admin.get("/admin/orders?status=REJECTED").get_data(as_text=True)
    assert rejected["order_number"] in html
    filtered = admin.get("/api/orders?status=REJECTED").get_json()["data"]
    assert [o["order_number"] for o in filtered] == [rejected["order_number"]]
    stats = admin.get("/api/orders/stats").get_json()["data"]
    assert (stats["total"], stats["pending"], stats["rejected"], stats["active"]) == (3, 1, 1, 1)
    assert admin.get(f"/orders/{pending['order_number']}").status_code == 200
    assert len(admin.get("/api/orders").get_json()["data"]) == 3

    act(admin, pending, "accept", expected=403)
    act(admin, pending, "cancel", expected=403)
    assert admin.post(f"/orders/{pending['order_number']}/accept").status_code == 403
    assert q1(app, "SELECT status FROM orders WHERE id = %s", (pending["id"],))["status"] == "PENDING"


# =========================================================================================
# Role-based access
# =========================================================================================
def test_role_based_access(app, client, maker, rival, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    rival_client, _ = rival
    product, _, _ = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 1)])
    number = order["order_number"]

    # Manufacturers and admins do not buy; dealers buy only from distributors.
    place(client, maker["id"], [line(product, "20 L", 1)], expected=403)
    place(dealer_client, maker["id"], [line(product, "20 L", 1)], expected=400)
    # People who are not party to the order cannot see or change it.
    for other in (rival_client, dealer_client):
        assert other.get(f"/api/orders/{number}").status_code == 404
        assert other.get(f"/orders/{number}").status_code == 404
    act(rival_client, order, "accept", expected=404)
    act(dealer_client, order, "accept", expected=403)
    act(dealer_client, order, "cancel", expected=404)
    # The buyer cannot accept its own order; the supplier cannot cancel it.
    act(dist, order, "accept", expected=403)
    act(client, order, "cancel", expected=403)
    assert dist.post(f"/orders/{number}/accept").status_code == 404
    assert client.post(f"/orders/{number}/cancel").status_code == 403
    # Role pages.
    assert dealer_client.get("/manufacturer/orders").status_code == 403
    assert client.get("/dealer/order-history").status_code == 403
    assert dealer_client.get("/distributor/inventory").status_code == 403
    assert dist.get("/admin/orders").status_code == 403
    assert dealer_client.get("/api/distributor/stock").status_code == 403
    assert dealer_client.get("/api/dispatches").status_code == 403
    assert q1(app, "SELECT status FROM orders")["status"] == "PENDING"


def test_unauthenticated_users_are_refused(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 1)])
    anonymous = app.test_client()
    for path in ("/api/orders", f"/api/orders/{order['order_number']}", "/api/orders/stats",
                 "/api/dispatches", "/api/distributor/stock"):
        assert anonymous.get(path).status_code == 401, path
    assert anonymous.post(f"/api/orders/{order['order_number']}/accept").status_code == 401
    for path in ("/manufacturer/orders", "/distributor/orders", "/dealer/order-history",
                 f"/orders/{order['order_number']}", "/admin/orders"):
        response = anonymous.get(path)
        assert response.status_code == 302 and "/login" in response.headers["Location"], path


# =========================================================================================
# Database consistency, rollback and concurrency
# =========================================================================================
def test_database_relationships_are_enforced(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, batch = stocked(client)
    order = accepted_order(client, dist, maker, product, 2)
    big = lot(app, batch["id"], "20 L")
    with app.app_context():
        # A reserved lot cannot be deleted from under its order.
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("DELETE FROM finished_goods_inventory WHERE id = %s", (big["id"],))
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("DELETE FROM products WHERE id = %s", (product["id"],))
        # Stock columns must always add up; reservations need exactly one source.
        with pytest.raises(pymysql.err.OperationalError):
            db.execute("UPDATE finished_goods_inventory SET quantity_reserved = 0 WHERE id = %s",
                       (big["id"],))
        item = db.query_one("SELECT id FROM order_items WHERE order_id = %s", (order["id"],))
        with pytest.raises(pymysql.err.OperationalError):
            db.execute("INSERT INTO order_allocations (order_id, order_item_id, quantity) "
                       "VALUES (%s, %s, 1)", (order["id"], item["id"]))
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("INSERT INTO orders (order_number, order_seq, order_type, buyer_id, "
                       "supplier_id, delivery_address, total_amount) VALUES "
                       "(%s, 99, 'DISTRIBUTOR_PURCHASE', %s, %s, 'x', 0)",
                       (order["order_number"], dist_user["id"], maker["id"]))
        # Deleting an order removes its lines, allocations and history with it.
        assert db.query_one("SELECT COUNT(*) AS n FROM order_items WHERE order_id = %s",
                            (order["id"],))["n"] == 1


def test_failed_acceptance_rolls_back_every_reservation(app, client, maker, distributor,
                                                        monkeypatch):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = place(dist, maker["id"], [line(product, "20 L", 2), line(product, "4 L", 2)])

    def broken(*args, **kwargs):
        raise pymysql.err.OperationalError(2013, "Lost connection during commit")
    monkeypatch.setattr(orders_module, "_set_status", broken)
    response = client.post(f"/api/orders/{order['order_number']}/accept")
    assert response.status_code == 500
    assert "database error" in response.get_json()["error"]["message"].lower()
    for size in ("20 L", "4 L"):
        row = lot(app, batch["id"], size)
        assert row["quantity_reserved"] == 0
    assert q1(app, "SELECT COUNT(*) AS n FROM order_allocations")["n"] == 0
    assert movements(app, movement_type="RESERVATION") == 0
    assert q1(app, "SELECT status FROM orders")["status"] == "PENDING"


def _accept_in_thread(app, supplier_id, order_id, barrier, results):
    try:
        with app.test_request_context():
            barrier.wait(timeout=10)
            orders_module.accept_order(supplier_id, supplier_id, order_id)
        results.append("accepted")
    except CatalogError as exc:
        results.append(exc.message)


def test_concurrent_acceptances_cannot_oversell(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    competing = [place(dist, maker["id"], [line(product, "20 L", 3)]) for _ in range(2)]
    barrier, results = threading.Barrier(2), []
    threads = [threading.Thread(target=_accept_in_thread,
                                args=(app, maker["id"], o["id"], barrier, results))
               for o in competing]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == 2 and results.count("accepted") == 1
    assert any("Not enough free stock" in r for r in results)
    big = lot(app, batch["id"], "20 L")
    assert (big["quantity_available"], big["quantity_reserved"]) == (1, 3)


def test_concurrent_duplicate_dispatch_deducts_once(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = accepted_order(client, dist, maker, product)
    act(client, order, "dispatch", **TRANSPORT)
    barrier, results = threading.Barrier(3), []

    def dispatch_now():
        try:
            with app.test_request_context():
                barrier.wait(timeout=10)
                orders_module.update_dispatch(maker["id"], maker["id"], order["id"],
                                              {"status": "DISPATCHED"})
            results.append("ok")
        except CatalogError as exc:
            results.append(exc.message)
    threads = [threading.Thread(target=dispatch_now) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == 3
    assert movements(app, movement_type="DISPATCH") == 1
    assert lot(app, batch["id"], "20 L")["quantity_dispatched"] == 3


def test_orders_persist_after_restart(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = delivered_to_distributor(app, client, dist, maker)
    fresh = create_app({"TESTING": True, "SECRET_KEY": "x", "DB_NAME": TEST_DB_NAME,
                        "WTF_CSRF_ENABLED": False})
    with fresh.app_context():
        order = orders_module.get_order(number=f"ORD-{maker['id']:03d}-00001")
        assert order["status"] == "DELIVERED" and order["dispatch_status"] == "DELIVERED"
        assert [h["status"] for h in orders_module.history(order["id"])] == WORKFLOW
        assert db.query_one("SELECT SUM(quantity_available) AS n FROM distributor_stock")["n"] == 3

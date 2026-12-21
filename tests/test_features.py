"""The six added features: product search and filters, report PDFs per section,
cancellation requests, return and damage requests, batch expiry, and profile
and password management, each checked with its role rules.
Run with:  python -m pytest -v tests/test_features.py"""
import io
import re
from datetime import date, timedelta

from tests.conftest import PASSWORD
from tests.test_customer_roles import delivered_customer_order, priced_stock, second_customer
from tests.test_refunds import receive_and_inspect
from tests.test_payments import complete, demo, start  # noqa: F401  (demo is a fixture)
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1, qall
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    _sign_in,
    dealer,
    delivered_to_distributor,
    distributor,
    line,
    place,
    stocked,
)
from tests.test_stage5_6 import flashes, order_status, page

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def free_dealer_packs(app, dealer_id):
    return int(q1(app, "SELECT COALESCE(SUM(quantity_available), 0) AS n FROM distributor_stock "
                       "WHERE distributor_id = %s", (dealer_id,))["n"])


def free_maker_packs(app, batch_id):
    return int(q1(app, "SELECT COALESCE(SUM(quantity_available), 0) AS n "
                       "FROM finished_goods_inventory WHERE batch_id = %s", (batch_id,))["n"])


# =========================================================================================
# 1. Product search and filters
# =========================================================================================
def test_manufacturer_product_search_and_filters(app, client, maker):
    product, _, _ = stocked(client)  # 4 x 20 L and 5 x 4 L packs free
    html = page(client, "/manufacturer/products")
    assert "Finished stock" in html and "In stock" in html and "Clear filters" not in html
    price = float(product["base_price"])
    for query, found in ((f"q={product['product_code']}", True), ("q=nothing-matches", False),
                         ("stock=in", True), ("stock=out", False), ("stock=low", False),
                         (f"min_price={price}&max_price={price}", True),
                         (f"min_price={price + 1}", False), (f"max_price={price - 1}", False),
                         (f"category={product['category']}&stock=in", True)):
        html = page(client, f"/manufacturer/products?{query}")
        assert (product["product_name"] in html) is found, query
        assert "Clear filters" in html, query
    # A bad price filter is reported and ignored.
    html = page(client, "/manufacturer/products?min_price=abc")
    assert "That filter was not applied." in html and product["product_name"] in html
    html = page(client, "/manufacturer/products?min_price=10&max_price=1")
    assert "The minimum price is higher than the maximum price." in html


def test_dealer_and_customer_filters_show_only_their_products(app, client, maker, distributor,
                                                              dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)  # 3 packs at 5400
    for query, found in (("stock=low", True), ("stock=in", False), ("stock=out", False),
                         ("min_price=5000&max_price=6000", True), ("max_price=100", False),
                         (f"category={product['category']}", True), ("category=Nope", True)):
        html = page(dist, f"/distributor/inventory?{query}")
        table = html[:html.index("Stock by production batch")] if "Stock by production batch" \
            in html else html
        assert (product["product_name"] in table) is found, query
    for query, found in (("stock=low", True), ("stock=in", False), ("min_price=5400", True),
                         ("min_price=5401", False), (f"q={product['product_code']}", True)):
        html = page(customer, f"/dealer/products?{query}")
        assert (f"/dealer/products/{product['id']}" in html) is found, query
    # Customers are offered only in-stock filters; others' pages stay closed.
    assert "Out of stock" not in page(customer, "/dealer/products")
    assert customer.get("/manufacturer/products").status_code == 403
    assert customer.get("/distributor/inventory").status_code == 403
    assert dist.get("/manufacturer/products").status_code == 403


# =========================================================================================
# 2. Report PDFs per section
# =========================================================================================
def test_each_report_section_downloads_as_its_own_pdf(app, client, maker, distributor):
    dist, dist_user = distributor
    delivered_to_distributor(app, client, dist, maker)
    html = page(client, "/reports?period=all")
    for sid in ("production", "inventory", "orders", "dispatch"):
        assert f"section={sid}" in html, sid
    response = client.get("/reports/export.pdf?period=all&section=production")
    body = response.get_data()
    assert response.status_code == 200 and body.startswith(b"%PDF")
    assert "production-report" in response.headers["Content-Disposition"]
    assert maker["company_name"].encode() in body and b"Production" in body
    assert b"Generated" in body
    assert client.get("/reports/export.pdf?section=nope").status_code == 404

    html = page(dist, "/reports?period=all")
    for sid in ("purchases", "sales", "inventory", "orders"):
        assert f"section={sid}" in html, sid
    body = dist.get("/reports/export.pdf?period=all&section=purchases").get_data()
    assert body.startswith(b"%PDF") and b"Purchase" in body
    assert dist_user["company_name"].encode() in body


# =========================================================================================
# 3. Cancellation requests
# =========================================================================================
def test_pending_order_cancels_at_once_confirmed_one_needs_approval(app, client, maker,
                                                                    distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)  # 3 free packs at the dealer
    pending = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    customer.post(f"/orders/{pending['order_number']}/cancel")
    assert order_status(app, pending) == "CANCELLED"

    order = place(customer, dist_user["id"], [line(product, "20 L", 2)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    assert free_dealer_packs(app, dist_user["id"]) == 1
    # Direct cancellation is no longer possible; a request is.
    customer.post(f"{url}/cancel")
    assert order_status(app, order) == "STOCK_RESERVED"
    assert "Request cancellation" in page(customer, url)
    customer.post(f"{url}/cancel-request", data={"reason": ""})
    assert q1(app, "SELECT cancel_request_status AS s FROM orders WHERE id = %s",
              (order["id"],))["s"] is None
    customer.post(f"{url}/cancel-request", data={"reason": "Bought elsewhere"})
    row = q1(app, "SELECT * FROM orders WHERE id = %s", (order["id"],))
    assert (row["cancel_request_status"], row["status"]) == ("PENDING", "STOCK_RESERVED")
    assert free_dealer_packs(app, dist_user["id"]) == 1          # nothing released yet
    assert "Cancellation requested" in page(customer, "/dealer/order-history")
    # The buyer cannot decide; the seller must give a reason to reject.
    assert customer.post(f"{url}/cancel-request/approve").status_code == 403
    dist.post(f"{url}/cancel-request/reject", data={"response": ""})
    assert q1(app, "SELECT cancel_request_status AS s FROM orders WHERE id = %s",
              (order["id"],))["s"] == "PENDING"
    dist.post(f"{url}/cancel-request/reject", data={"response": "Already packed"})
    row = q1(app, "SELECT * FROM orders WHERE id = %s", (order["id"],))
    assert (row["cancel_request_status"], row["status"], row["cancel_request_response"]) == (
        "REJECTED", "STOCK_RESERVED", "Already packed")
    assert "Already packed" in page(customer, url)
    # One request per order.
    customer.post(f"{url}/cancel-request", data={"reason": "Again"})
    assert "already requested" in flashes(customer)


def test_approved_cancellation_releases_stock_and_opens_a_refund(app, demo, client, maker,
                                                                 distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", 2)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    txn = start(customer, order)
    complete(customer, txn)
    customer.post(f"{url}/cancel-request", data={"reason": "Project postponed"})
    dist.post(f"{url}/cancel-request/approve")
    row = q1(app, "SELECT * FROM orders WHERE id = %s", (order["id"],))
    assert (row["status"], row["cancel_request_status"], row["payment_status"]) == (
        "CANCELLED", "APPROVED", "REFUND_REQUESTED")
    assert free_dealer_packs(app, dist_user["id"]) == 3
    assert q1(app, "SELECT refund_status FROM payments WHERE transaction_id = %s",
              (txn,))["refund_status"] == "REQUESTED"


def test_dispatched_order_cannot_be_cancelled(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    assert "Request cancellation" not in page(customer, url)
    customer.post(f"{url}/cancel-request", data={"reason": "Too late"})
    assert "can be requested only before it is dispatched" in flashes(customer)
    assert order_status(app, order) == "DISPATCHED"


# =========================================================================================
# 4. Return and damage requests
# =========================================================================================
def test_customer_return_restocks_the_dealer_only_when_completed(app, actions, client, maker,
                                                                 distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)          # 3 packs
    order = delivered_customer_order(app, dist, customer, dist_user, product, 2)
    assert free_dealer_packs(app, dist_user["id"]) == 1
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (order["id"],))["id"]
    assert "Request a return" in page(customer, f"/orders/{order['order_number']}")
    assert order["order_number"] in page(customer, "/returns/new")

    # Too many packs, a missing reason or a non-image file are refused.
    for data in ({"quantity": "3", "reason": "x"}, {"quantity": "1", "reason": ""}):
        response = customer.post("/returns/new", data={"item_id": item, "request_type": "RETURN",
                                                       **data})
        assert response.status_code == 400
    response = customer.post("/returns/new", data={
        "item_id": item, "request_type": "RETURN", "quantity": "1", "reason": "Wrong shade",
        "image": (io.BytesIO(b"not an image"), "x.png")}, content_type="multipart/form-data")
    assert response.status_code == 400 and b"JPEG, PNG or WebP" in response.data
    assert q1(app, "SELECT COUNT(*) AS n FROM return_requests")["n"] == 0

    response = customer.post("/returns/new", data={
        "item_id": item, "request_type": "RETURN", "quantity": "1", "reason": "Wrong shade",
        "image": (io.BytesIO(PNG), "photo.png")}, content_type="multipart/form-data")
    assert response.status_code == 302
    number = re.search(r"/returns/(RET-\d+)", response.headers["Location"])[1]
    row = q1(app, "SELECT * FROM return_requests WHERE request_number = %s", (number,))
    assert (row["status"], row["flow"], row["quantity"], row["supplier_id"]) == (
        "PENDING", "CUSTOMER_TO_DEALER", 1, dist_user["id"])
    assert customer.get(f"/returns/{number}/image").get_data() == PNG
    assert number in page(dist, "/returns")

    # Access: another customer and the manufacturer cannot see or act on it.
    other, _ = second_customer(app, actions)
    assert other.get(f"/returns/{number}").status_code == 404
    assert other.get(f"/returns/{number}/image").status_code == 404
    assert client.post(f"/returns/{number}/approve").status_code == 404
    assert customer.post(f"/returns/{number}/approve").status_code == 403

    # Receiving needs approval first; stock changes only after the inspection.
    dist.post(f"/returns/{number}/receive")
    assert "Only an approved request" in flashes(dist)
    dist.post(f"/returns/{number}/approve", data={"response": "Send it back"})
    assert free_dealer_packs(app, dist_user["id"]) == 1
    dist.post(f"/returns/{number}/receive")
    assert free_dealer_packs(app, dist_user["id"]) == 1      # received, not inspected yet
    receive_and_inspect(dist, number, receive=False, sellable=1)
    assert free_dealer_packs(app, dist_user["id"]) == 2
    # The order was never paid: nothing to refund, so the dealer closes it.
    dist.post(f"/returns/{number}/close")
    assert q1(app, "SELECT status FROM return_requests WHERE request_number = %s",
              (number,))["status"] == "COMPLETED"
    events = [r["status"] for r in qall(
        app, "SELECT e.status FROM return_request_events e JOIN return_requests r "
             "ON r.id = e.request_id WHERE r.request_number = %s ORDER BY e.id", (number,))]
    assert events == ["PENDING", "APPROVED", "RECEIVED", "INSPECTED", "COMPLETED"]
    assert "Completed" in page(customer, f"/returns/{number}")
    # Only 1 more pack of that line can still be claimed.
    response = customer.post("/returns/new", data={"item_id": item, "request_type": "DAMAGE",
                                                   "quantity": "2", "reason": "Dented"})
    assert response.status_code == 400


def test_damage_claims_and_rejections_do_not_restock(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, 2)
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (order["id"],))["id"]
    numbers = []
    for kind in ("DAMAGE", "RETURN"):
        response = customer.post("/returns/new", data={"item_id": item, "request_type": kind,
                                                       "quantity": "1", "reason": kind})
        numbers.append(re.search(r"(RET-\d+)", response.headers["Location"])[1])
    damage, unwanted = numbers
    dist.post(f"/returns/{damage}/approve")
    receive_and_inspect(dist, damage, damaged=1)
    assert free_dealer_packs(app, dist_user["id"]) == 1       # damaged packs written off
    dist.post(f"/returns/{unwanted}/reject", data={"response": ""})
    assert q1(app, "SELECT status FROM return_requests WHERE request_number = %s",
              (unwanted,))["status"] == "PENDING"
    dist.post(f"/returns/{unwanted}/reject", data={"response": "Opened tin"})
    row = q1(app, "SELECT * FROM return_requests WHERE request_number = %s", (unwanted,))
    assert (row["status"], row["response"]) == ("REJECTED", "Opened tin")
    assert free_dealer_packs(app, dist_user["id"]) == 1


def test_dealer_returns_packs_to_the_manufacturer(app, client, maker, distributor):
    dist, dist_user = distributor
    product, batch, purchase = delivered_to_distributor(app, client, dist, maker, 3)
    maker_free = free_maker_packs(app, batch["id"])
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (purchase["id"],))["id"]
    response = dist.post("/returns/new", data={"item_id": item, "request_type": "RETURN",
                                               "quantity": "2", "reason": "Over-ordered"})
    number = re.search(r"(RET-\d+)", response.headers["Location"])[1]
    assert number in page(client, "/returns")                  # the manufacturer reviews it
    client.post(f"/returns/{number}/approve")
    receive_and_inspect(client, number, sellable=2)
    assert free_dealer_packs(app, dist_user["id"]) == 1
    assert free_maker_packs(app, batch["id"]) == maker_free + 2
    assert q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions "
                   "WHERE movement_type = 'RETURN'")["n"] == 1


# =========================================================================================
# 5. Batch expiry
# =========================================================================================
def test_completed_batch_gets_an_expiry_date_that_can_be_changed(app, client, maker):
    _, _, batch = stocked(client)
    row = q1(app, "SELECT * FROM production_batches WHERE id = %s", (batch["id"],))
    made = row["completed_at"].date()
    assert row["expiry_date"] is not None and (row["expiry_date"] - made).days >= 365 * 2 - 2
    html = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Expiry date" in html and "Normal" in html
    url = f"/manufacturer/production/{batch['id']}/expiry"
    client.post(url, data={"expiry_date": (made - timedelta(days=1)).isoformat()})
    assert "must be after the manufacturing date" in flashes(client)
    soon = date.today() + timedelta(days=10)
    client.post(url, data={"expiry_date": soon.isoformat()})
    assert q1(app, "SELECT expiry_date FROM production_batches WHERE id = %s",
              (batch["id"],))["expiry_date"] == soon
    html = page(client, "/manufacturer/inventory/finished-goods")
    assert "Expiring soon" in html
    html = page(client, "/manufacturer/inventory/finished-goods?expiry=soon")
    assert batch["batch_code"] in html
    assert batch["batch_code"] not in page(client,
                                           "/manufacturer/inventory/finished-goods?expiry=expired")


def test_expired_batches_are_not_sold_or_dispatched(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, batch = stocked(client)
    past = date.today() - timedelta(days=1)

    # Manufacturer stock: an order accepted before expiry cannot be dispatched after it.
    order = place(dist, maker["id"], [line(product, "20 L", 1)])
    client.post(f"/orders/{order['order_number']}/accept")
    with app.app_context():
        from database.db import execute
        execute("UPDATE production_batches SET expiry_date = %s WHERE id = %s",
                (past, batch["id"]))
    client.post(f"/orders/{order['order_number']}/process")
    client.post(f"/orders/{order['order_number']}/dispatch",
                data={"status": "DISPATCHED", **TRANSPORT})
    assert "Expired stock cannot be dispatched" in flashes(client)
    assert order_status(app, order) != "DISPATCHED"
    # ...and it is no longer offered to dealers.
    assert product["product_name"] not in page(dist, "/distributor/orders/new")
    assert "Expired" in page(client, "/manufacturer/inventory/finished-goods?expiry=expired")


def test_expired_dealer_stock_is_hidden_from_customers(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch = priced_stock(app, client, maker, dist)
    assert f"/dealer/products/{product['id']}" in page(customer, "/dealer/products")
    with app.app_context():
        from database.db import execute
        execute("UPDATE production_batches SET expiry_date = %s WHERE id = %s",
                (date.today() - timedelta(days=1), batch["id"]))
    assert f"/dealer/products/{product['id']}" not in page(customer, "/dealer/products")
    place(customer, dist_user["id"], [line(product, "20 L", 1)], expected=409)
    html = page(dist, "/distributor/inventory?expiry=expired")
    assert batch["batch_code"] in html and "Expired" in html


# =========================================================================================
# 6. Profile and password management
# =========================================================================================
def test_profile_and_password_for_each_business_role(app, client, maker, distributor, dealer):
    for who, (c, user) in (("maker", (client, maker)), ("dealer", distributor),
                           ("customer", dealer)):
        html = page(c, "/profile")
        assert user["email"] in html and "password_hash" not in html and PASSWORD not in html
        c.post("/profile/edit", data={"full_name": f"Updated {who}", "phone": "9876543210"})
        assert q1(app, "SELECT full_name FROM users WHERE id = %s",
                  (user["id"],))["full_name"] == f"Updated {who}"
        before = q1(app, "SELECT password_hash FROM users WHERE id = %s",
                    (user["id"],))["password_hash"]
        # Wrong current password, then a mismatched confirmation: both refused.
        for data in ({"current_password": "Wrong12345", "password": "NewPaint123",
                      "confirm_password": "NewPaint123"},
                     {"current_password": PASSWORD, "password": "NewPaint123",
                      "confirm_password": "Other12345"}):
            c.post("/profile/password", data=data)
            assert q1(app, "SELECT password_hash FROM users WHERE id = %s",
                      (user["id"],))["password_hash"] == before, (who, data)
        c.post("/profile/password", data={"current_password": PASSWORD,
                                          "password": "NewPaint123",
                                          "confirm_password": "NewPaint123"})
        after = q1(app, "SELECT password_hash FROM users WHERE id = %s",
                   (user["id"],))["password_hash"]
        assert after != before and "NewPaint123" not in after

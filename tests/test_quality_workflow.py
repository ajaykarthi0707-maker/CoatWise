"""Quality approval before packaging, passport and delivery control, dealer selling
prices and dealer profit, and the payment receipts / statements.

Scenarios (from the specification):
  1  Quality approved: produce -> approve -> pack -> passport -> deliver to the
     dealer -> dealer sets a price -> customer buys -> dealer profit.
  2  Quality rejected: packaging, passport and delivery are all blocked.
  3  Pending quality test: packaging, passport and delivery are all blocked.
  4  Dealer pricing: buy a 20 L bucket at 2,000, sell at 2,500, two sold ->
     sales 5,000, cost 4,000, profit 1,000.
  5  An equal or lower selling price is refused.
Run with:
    python -m pytest -v tests/test_quality_workflow.py
"""
import io
import re
from decimal import Decimal

import pytest

from database import db
from modules import distributor_stock
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import (approve_quality, pack_in_buckets, q1, reject_quality, run_batch,
                               setup_recipe, stock_buckets)
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    act,
    dealer,
    distributor,
    line,
    place,
)
from tests.test_stage5_6 import flashes, order_status, page

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
BUCKETS_20 = [{"pack_size": "20 L", "packs": 5}]  # 100 L


# --- Helpers --------------------------------------------------------------------------
def produced(client):
    """A batch completed with 100 L produced: Pending Quality Test, nothing packed."""
    product, materials, formulation = setup_recipe(client)
    for material in materials.values():
        response = client.post("/api/inventory/adjustments", json={
            "raw_material_id": material["id"], "direction": "IN", "quantity": 1000,
            "reason": "Stock for workflow tests"})
        assert response.status_code in (200, 201), response.get_json()
    batch = run_batch(client, product, formulation, 100, BUCKETS_20, pack=False)
    assert batch["status"] == "COMPLETED"
    return product, batch


def manufacturer_price(app, product, per_litre):
    """The manufacturer's price to dealers (20 L pack = 20 x per_litre)."""
    with app.app_context():
        db.execute("UPDATE products SET base_price = %s WHERE id = %s", (per_litre, product["id"]))


def lots(app, batch):
    return q1(app, "SELECT COUNT(*) AS n FROM finished_goods_inventory WHERE batch_id = %s",
              (batch["id"],))["n"]


def deliver_to_dealer(client, dist, maker_user, product, packs=3):
    order = place(dist, maker_user["id"], [line(product, "20 L", packs)])
    act(client, order, "accept")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return order


def set_price(dist, product, price, expected=200):
    response = dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": str(price)})
    assert response.status_code == expected, response.get_json()
    return response.get_json()


def customer_buys(app, dist, customer, dist_user, product, packs):
    order = place(customer, dist_user["id"], [line(product, "20 L", packs)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    customer.post(f"{url}/confirm-delivery")
    assert order_status(app, order) == "DELIVERED"
    return order


def profit_of(app, dist_user):
    with app.app_context():
        return distributor_stock.profit(dist_user["id"])


def blocked_everywhere(app, client, dist, maker_user, product, batch):
    """Packaging, passport and delivery to a dealer are all refused for ``batch``."""
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20, expected=409)
    assert lots(app, batch) == 0
    passport = client.post("/api/passports", json={"batch_id": batch["id"]})
    assert passport.status_code in (400, 409), passport.get_json()
    assert q1(app, "SELECT COUNT(*) AS n FROM digital_product_passports WHERE batch_id = %s",
              (batch["id"],))["n"] == 0
    # Nothing is offered to dealers, and an order for it is refused.
    offered = dist.get(f"/api/orders/catalogue?supplier_id={maker_user['id']}").get_json()["data"]
    assert offered == []
    refused = place(dist, maker_user["id"], [line(product, "20 L", 1)], expected=409)
    assert "no free stock" in refused["error"]["message"]


# =========================================================================================
# Scenario 1 + 4: approved batch all the way to the customer, with the dealer's profit
# =========================================================================================
def test_scenario_1_and_4_approved_batch_reaches_the_customer_with_profit(
        app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch = produced(client)

    # Pending Quality Test: shown on the batch page, nothing to sell yet.
    html = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Start quality approval" in html
    assert lots(app, batch) == 0

    # Quality approved -> pack in buckets -> finished goods.
    assert approve_quality(client, batch["id"])["status"] == "PASSED"
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    lot = q1(app, "SELECT * FROM finished_goods_inventory WHERE batch_id = %s", (batch["id"],))
    assert (lot["pack_size"], lot["quantity_available"]) == ("20 L", 5)

    # QR Paint Passport with the quality status and the pack size.
    passport = client.post("/api/passports", json={"batch_id": batch["id"]})
    assert passport.status_code == 201, passport.get_json()
    token = passport.get_json()["data"]["verify_token"]
    public = app.test_client().get(f"/verify/{token}").get_data(as_text=True)
    for text in (product["product_name"], product["product_code"], batch["batch_code"],
                 "Manufacturing date", "Expiry date", "Quality approved", "Packed in", "20 L"):
        assert text in public, text

    # Delivered to the dealer at the manufacturer's price: 2,000 per 20 L bucket.
    manufacturer_price(app, product, 100)
    order = deliver_to_dealer(client, dist, maker, product, packs=3)
    assert Decimal(q1(app, "SELECT unit_price FROM order_items WHERE order_id = %s",
                      (order["id"],))["unit_price"]) == Decimal("2000.00")

    # The dealer sets 2,500; the customer sees 2,500 (not 2,000) and buys two.
    set_price(dist, product, "2500")
    catalogue = customer.get(f"/api/orders/catalogue?supplier_id={dist_user['id']}").get_json()["data"]
    assert [(c["pack_size"], Decimal(str(c["price"]))) for c in catalogue] == [
        ("20 L", Decimal("2500.00"))]
    sale = customer_buys(app, dist, customer, dist_user, product, 2)
    assert Decimal(q1(app, "SELECT line_total FROM order_items WHERE order_id = %s",
                      (sale["id"],))["line_total"]) == Decimal("5000.00")

    # Scenario 4: sales 5,000 - cost 4,000 = profit 1,000 (margin 20 %).
    figures = profit_of(app, dist_user)
    assert (figures["sales"], figures["cost"], figures["profit"]) == (
        Decimal("5000.00"), Decimal("4000.00"), Decimal("1000.00"))
    assert figures["margin_percent"] == Decimal("20.00") and figures["packs"] == 2
    row = figures["lines"][0]
    assert (row["pack_size"], row["purchase_price"], row["selling_price"], row["profit_per_pack"],
            row["profit"]) == ("20 L", Decimal("2000.00"), Decimal("2500.00"),
                               Decimal("500.00"), Decimal("1000.00"))
    html = page(dist, "/dashboard/distributor")
    for text in ("Dealer Profit", "Total Purchase Cost", "₹4,000.00", "₹5,000.00", "₹1,000.00"):
        assert text in html, text


def test_new_prices_apply_to_future_orders_only(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch = produced(client)
    approve_quality(client, batch["id"])
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    manufacturer_price(app, product, 100)
    deliver_to_dealer(client, dist, maker, product, packs=3)
    set_price(dist, product, "2500")
    first = customer_buys(app, dist, customer, dist_user, product, 2)

    set_price(dist, product, "2700")  # a later price change
    assert Decimal(q1(app, "SELECT unit_price FROM order_items WHERE order_id = %s",
                      (first["id"],))["unit_price"]) == Decimal("2500.00")
    assert profit_of(app, dist_user)["sales"] == Decimal("5000.00")
    later = customer_buys(app, dist, customer, dist_user, product, 1)
    assert Decimal(q1(app, "SELECT unit_price FROM order_items WHERE order_id = %s",
                      (later["id"],))["unit_price"]) == Decimal("2700.00")
    figures = profit_of(app, dist_user)
    assert (figures["sales"], figures["cost"], figures["profit"]) == (
        Decimal("7700.00"), Decimal("6000.00"), Decimal("1700.00"))


def test_pending_orders_do_not_count_and_returns_reduce_profit(app, client, maker, distributor,
                                                               dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch = produced(client)
    approve_quality(client, batch["id"])
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    manufacturer_price(app, product, 100)
    deliver_to_dealer(client, dist, maker, product, packs=5)
    set_price(dist, product, "2500")

    place(customer, dist_user["id"], [line(product, "20 L", 1)])  # pending: not a sale
    assert profit_of(app, dist_user)["sales"] == 0
    sale = customer_buys(app, dist, customer, dist_user, product, 2)
    assert profit_of(app, dist_user)["profit"] == Decimal("1000.00")

    # One bucket returned and restocked: its sale and cost are reversed.
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (sale["id"],))["id"]
    response = customer.post("/returns/new", data={
        "item_id": item, "request_type": "RETURN", "quantity": "1", "reason": "Wrong shade",
        "image": (io.BytesIO(PNG), "photo.png")}, content_type="multipart/form-data")
    assert response.status_code == 302
    number = re.search(r"/returns/(RET-\d+)", response.headers["Location"])[1]
    dist.post(f"/returns/{number}/approve", data={"response": "Send it back"})
    from tests.test_refunds import receive_and_inspect
    receive_and_inspect(dist, number, sellable=1)
    figures = profit_of(app, dist_user)
    assert (figures["sales"], figures["cost"], figures["profit"], figures["packs"]) == (
        Decimal("2500.00"), Decimal("2000.00"), Decimal("500.00"), 1)


# =========================================================================================
# Scenario 2: quality rejected
# =========================================================================================
def test_scenario_2_rejected_batch_is_blocked_everywhere(app, client, maker, distributor):
    dist, _ = distributor
    product, batch = produced(client)
    assert reject_quality(client, batch["id"], remarks="Viscosity 140 cP, above 110")["status"] \
        == "FAILED"
    blocked_everywhere(app, client, dist, maker, product, batch)
    # The rejection and its reason are shown.
    html = page(client, f"/manufacturer/packaging/batch/{batch['id']}")
    assert "Quality Rejected" in html or "quality rejected" in html.lower()
    detail = page(client, f"/manufacturer/production/{batch['id']}")
    assert "Viscosity 140 cP, above 110" in detail


def test_rejecting_needs_remarks_and_failed_values_cannot_be_approved(app, client, maker):
    _, batch = produced(client)
    url = f"/api/quality/batches/{batch['id']}/tests"
    test = client.post(url, json={})
    if test.status_code == 400:
        client.post("/api/quality/parameters", json={
            "parameter_name": "Batch release check", "parameter_code": "QC-RELEASE", "unit": "",
            "value_type": "PASS_FAIL", "min_value": None, "max_value": None,
            "is_mandatory": True, "status": "ACTIVE"})
        test = client.post(url, json={})
    test = test.get_json()["data"]
    failing = [{"parameter_id": r["parameter_id"], "value": "FAIL"} for r in test["results"]]
    submit = f"/api/quality/tests/{test['id']}/submit"
    approve = client.post(submit, json={"results": failing, "decision": "APPROVE"})
    assert approve.status_code == 409 and "cannot be approved" in approve.get_json()["error"]["message"]
    no_reason = client.post(submit, json={"results": failing, "decision": "REJECT", "remarks": ""})
    assert no_reason.status_code == 400
    assert q1(app, "SELECT status FROM quality_tests WHERE id = %s", (test["id"],))["status"] \
        != "FAILED"


# =========================================================================================
# Scenario 3: pending quality test
# =========================================================================================
def test_scenario_3_untested_batch_is_blocked_everywhere(app, client, maker, distributor):
    dist, _ = distributor
    product, batch = produced(client)
    blocked_everywhere(app, client, dist, maker, product, batch)
    html = page(client, f"/manufacturer/packaging/batch/{batch['id']}")
    assert "data-bucket-calc" not in html


def test_approved_but_unpacked_batch_gets_no_passport(app, client, maker):
    _, batch = produced(client)
    approve_quality(client, batch["id"])
    response = client.post("/api/passports", json={"batch_id": batch["id"]})
    assert response.status_code == 409
    assert "has not been packed yet" in response.get_json()["error"]["message"]


def test_dispatch_and_delivery_recheck_the_quality_status(app, client, maker, distributor):
    """Even if a batch's approval were changed after an order reserved its stock,
    the order could not be dispatched or delivered."""
    dist, _ = distributor
    product, batch = produced(client)
    approve_quality(client, batch["id"])
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    order = place(dist, maker["id"], [line(product, "20 L", 2)])
    act(client, order, "accept")
    with app.app_context():
        db.execute("UPDATE quality_tests SET status = 'FAILED' WHERE batch_id = %s", (batch["id"],))
    refused = act(client, order, "dispatch", expected=409, status="DISPATCHED", **TRANSPORT)
    assert "has not passed quality testing" in refused["error"]["message"]
    assert order_status(app, order) != "DISPATCHED"


# =========================================================================================
# Scenario 5: invalid selling price
# =========================================================================================
@pytest.mark.parametrize("price", ["2000", "1999.99", "1500"])
def test_scenario_5_selling_price_must_be_above_the_purchase_price(app, client, maker,
                                                                    distributor, price):
    dist, dist_user = distributor
    product, batch = produced(client)
    approve_quality(client, batch["id"])
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    manufacturer_price(app, product, 100)
    deliver_to_dealer(client, dist, maker, product, packs=2)
    before = q1(app, "SELECT selling_price FROM distributor_stock WHERE distributor_id = %s",
                (dist_user["id"],))["selling_price"]

    body = set_price(dist, product, price, expected=400)
    assert "must be higher than your purchase price of ₹2,000.00" in body["error"]["message"]
    # The page form shows the same message and saves nothing.
    dist.post("/distributor/inventory/price", data={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": price})
    assert "must be higher than your purchase price" in flashes(dist)
    assert q1(app, "SELECT selling_price FROM distributor_stock WHERE distributor_id = %s",
              (dist_user["id"],))["selling_price"] == before
    # The stock page sets the browser minimum just above the purchase price.
    html = page(dist, "/distributor/inventory")
    assert 'min="2000.01"' in html
    set_price(dist, product, "2000.01")  # anything above is accepted


# =========================================================================================
# Payment receipts and statements (PDF)
# =========================================================================================
def test_dealer_payment_receipt_and_statement_pdfs(app, client, maker, distributor, actions):
    from tests.test_receivables import invoice_of, payments_of, submit, verify
    dist, _ = distributor
    product, batch = produced(client)
    approve_quality(client, batch["id"])
    stock_buckets(client, per_size=50)
    pack_in_buckets(client, batch["id"], BUCKETS_20)
    order = deliver_to_dealer(client, dist, maker, product, packs=2)
    submit(dist, order, "4000", "UTR-STMT-1")
    receipt = payments_of(app, order)[0]["receipt_number"]
    verify(client, receipt)

    for who in (dist, client):
        pdf = who.get(f"/receivables/payments/{receipt}/receipt.pdf")
        assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")
        for text in (b"PAYMENT RECEIPT", receipt.encode(), b"UTR-STMT-1", b"Rs 4,000.00"):
            assert text in pdf.data, text
        statement = who.get(f"/receivables/{invoice_of(order)}/statement.pdf")
        assert statement.status_code == 200 and statement.mimetype == "application/pdf"
        assert b"PAYMENT STATEMENT" in statement.data and b"UTR-STMT-1" in statement.data
    detail = page(dist, f"/invoices/{invoice_of(order)}")
    assert "Payment statement (PDF)" in detail

    # Someone else cannot download either document.
    from tests.test_phase3 import _sign_in
    other = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "other-dealer@example.com", client=other)
    assert other.get(f"/receivables/payments/{receipt}/receipt.pdf").status_code in (403, 404)
    assert other.get(f"/receivables/{invoice_of(order)}/statement.pdf").status_code in (403, 404)


def test_payment_history_downloads_a_transactions_pdf(app, client, maker, distributor):
    dist, _ = distributor
    html = page(dist, "/payments")
    assert "Download transactions (PDF)" in html
    pdf = dist.get("/payments/statement.pdf")
    assert pdf.status_code == 200 and pdf.mimetype == "application/pdf"
    assert pdf.data.startswith(b"%PDF") and b"PAYMENT TRANSACTIONS" in pdf.data
    assert app.test_client().get("/payments/statement.pdf").status_code == 302  # signed out

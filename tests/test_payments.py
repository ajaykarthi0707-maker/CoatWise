"""DEMO / SIMULATED payments: the shared payment page, the demo checkout with its
three outcomes (success, failure, cancel), order and payment status staying in step,
stock never touched by a payment, history kept apart by flow, receipts, refunds and
access rules. No payment gateway exists, and the tests prove no network call is made.
Run with:  python -m pytest -v tests/test_payments.py"""
import re
import urllib.request

import pytest

from modules import payments
from tests.test_customer_roles import priced_stock, second_customer
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    dealer,
    delivered_to_distributor,
    distributor,
    line,
    place,
)
from tests.test_stage5_6 import page


@pytest.fixture()
def demo(app, monkeypatch):
    """18 % GST, and any attempt to reach the network fails the test."""
    app.config.update(PAYMENT_TAX_PERCENT="18")
    calls = []

    def no_network(*args, **kwargs):
        calls.append(args)
        raise AssertionError("a payment must never call an outside service")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    return calls


def payment_row(app, transaction_id):
    return q1(app, "SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))


def order_row(app, order):
    return q1(app, "SELECT * FROM orders WHERE id = %s", (order["id"],))


def confirmed_customer_order(app, client, maker_user, dist, dist_user, customer, packs=2,
                             product=None):
    """A customer order of 20 L packs at 5400 each (2 packs: subtotal 10,800) accepted
    by the dealer. Without `product`, the dealer is first stocked with 3 packs."""
    if product is None:
        product, _ = priced_stock(app, client, maker_user, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", packs)])
    dist.post(f"/orders/{order['order_number']}/accept")
    return order


def start(customer, order):
    response = customer.post(f"/payments/order/{order['order_number']}/start")
    assert response.status_code == 302, response.get_data(as_text=True)[-500:]
    match = re.search(r"/payments/(TXN\w+)/checkout", response.headers["Location"])
    assert match, response.headers["Location"]
    return match[1]


def simulate(payer, transaction_id, outcome):
    response = payer.post(f"/payments/{transaction_id}/simulate/{outcome}")
    assert response.status_code == 302, response.status_code
    return response


def complete(payer, transaction_id):
    simulate(payer, transaction_id, "success")


def stock_snapshot(app):
    """Every stock figure and movement count; a payment must leave all of them alone."""
    return (
        [tuple(r.values()) for r in app_rows(app, "SELECT id, quantity_available, "
                                                   "quantity_reserved FROM finished_goods_inventory ORDER BY id")],
        [tuple(r.values()) for r in app_rows(app, "SELECT * FROM distributor_stock ORDER BY id")],
        q1(app, "SELECT COUNT(*) AS n FROM inventory_transactions")["n"],
        q1(app, "SELECT COUNT(*) AS n FROM distributor_stock_movements")["n"],
        [tuple(r.values()) for r in app_rows(app, "SELECT id, status FROM orders ORDER BY id")],
    )


def app_rows(app, sql, params=()):
    from database.db import query_all
    with app.app_context():
        return query_all(sql, params)


# =========================================================================================
# The payment page
# =========================================================================================
def test_payment_page_shows_amounts_and_demo_labels(app, demo, client, maker, distributor,
                                                    dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", 2)])
    url = f"/payments/order/{order['order_number']}"

    html = page(customer, url)
    assert "You can pay once the supplier has confirmed the order." in html
    assert "Proceed to Payment" not in page(customer, f"/orders/{order['order_number']}")
    assert customer.post(f"{url}/start").status_code == 302
    assert q1(app, "SELECT COUNT(*) AS n FROM payments")["n"] == 0

    dist.post(f"/orders/{order['order_number']}/accept")
    assert "Proceed to Payment" in page(customer, f"/orders/{order['order_number']}")
    assert "> Pay</a>" in page(customer, "/dealer/order-history")
    html = page(customer, url)
    for text in (order["order_number"], product["product_name"], "Subtotal", "10,800.00",
                 "GST (18%)", "1,944.00", "Amount payable", "12,744.00", "DEMO / SIMULATED",
                 "no real money", "Pay now", "Unpaid"):
        assert text in html, text
    # No gateway, no keys, no outside script: the strict page policy holds everywhere.
    assert "razorpay" not in html.lower()
    assert "razorpay" not in customer.get(url).headers["Content-Security-Policy"].lower()
    assert not app.config.get("RAZORPAY_KEY_ID")


def test_demo_checkout_asks_for_no_payment_details(app, demo, client, maker, distributor,
                                                   dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    html = page(customer, f"/payments/{txn}/checkout")
    for text in ("Simulate successful payment", "Simulate failed payment", "Cancel payment",
                 "DEMO / SIMULATED", txn, "12,744.00"):
        assert text in html, text
    # Only the three outcome forms: no card, UPI or bank fields of any kind.
    inputs = re.findall(r'<input[^>]*name="([^"]+)"', html)
    assert set(inputs) <= {"csrf_token", "q"}, inputs
    for word in ("card number", "cvv", "upi id", "ifsc", "account number"):
        assert word not in html.lower(), word
    assert demo == []  # nothing reached the network


# =========================================================================================
# Success, failure and cancel
# =========================================================================================
def test_successful_simulation_pays_the_order_once(app, demo, client, maker, distributor,
                                                   dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    before = stock_snapshot(app)
    txn = start(customer, order)
    row = payment_row(app, txn)
    assert (row["status"], row["flow"], row["payer_role"], row["payee_id"], row["method"]) == (
        "PENDING", "CUSTOMER_TO_DEALER", "DEALER", dist_user["id"], "DEMO")
    assert (str(row["subtotal"]), str(row["tax_amount"]), str(row["amount"])) == (
        "10800.00", "1944.00", "12744.00")
    assert re.fullmatch(r"TXN\d{14}[0-9A-F]{8}", txn)
    assert order_row(app, order)["payment_status"] == "UNPAID"

    complete(customer, txn)
    paid = payment_row(app, txn)
    assert (paid["status"], paid["method"], order_row(app, order)["payment_status"]) == (
        "PAID", "DEMO", "PAID")
    assert re.fullmatch(r"DEMO-PAY-\d{14}-[0-9A-F]{8}", paid["gateway_payment_id"])
    assert paid["paid_at"] is not None and paid["failure_reason"] is None
    html = page(customer, f"/payments/{txn}")
    for text in ("Payment successful", "Download receipt", "DEMO / SIMULATED",
                 "simulated (demo) payment", paid["gateway_payment_id"]):
        assert text in html, text
    assert "Proceed to Payment" not in page(customer, f"/orders/{order['order_number']}")

    # A second click, or any other outcome afterwards, changes nothing.
    complete(customer, txn)
    simulate(customer, txn, "failure")
    simulate(customer, txn, "cancel")
    again = payment_row(app, txn)
    assert (again["status"], again["gateway_payment_id"], again["paid_at"]) == (
        "PAID", paid["gateway_payment_id"], paid["paid_at"])
    # A paid order cannot be paid again.
    customer.post(f"/payments/order/{order['order_number']}/start")
    assert q1(app, "SELECT COUNT(*) AS n FROM payments WHERE order_id = %s",
              (order["id"],))["n"] == 1
    assert q1(app, "SELECT COUNT(*) AS n FROM notifications WHERE kind = 'PAYMENT_SUCCESS'")[
        "n"] == 1
    # Paying never touches stock or the order's own status.
    assert stock_snapshot(app) == before

    receipt = customer.get(f"/payments/{txn}/receipt.pdf")
    body = receipt.get_data()
    assert receipt.mimetype == "application/pdf" and body.startswith(b"%PDF")
    for text in (txn, order["order_number"], "12,744.00", "1,944.00",
                 customer_user["company_name"], "DEMO / SIMULATED", "no real money"):
        assert text.encode() in body, text
    assert dist.get(f"/payments/{txn}/receipt.pdf").status_code == 200  # payee too
    invoice = customer.get(f"/orders/{order['order_number']}/invoice.pdf").get_data()
    assert b"12,744.00" in invoice and b"GST" in invoice and b"DEMO / SIMULATED" in invoice
    assert demo == []


def test_failed_simulation_keeps_the_order_unpaid_and_can_be_retried(app, demo, client,
                                                                     maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    before = stock_snapshot(app)
    txn = start(customer, order)
    simulate(customer, txn, "failure")
    row = payment_row(app, txn)
    assert row["status"] == "FAILED" and "Simulated failure" in row["failure_reason"]
    assert row["paid_at"] is None and row["gateway_payment_id"] is None
    assert order_row(app, order)["payment_status"] == "UNPAID"   # stored value
    # ... shown everywhere as "Payment failed", with a way to pay again.
    assert "Payment failed" in page(customer, f"/orders/{order['order_number']}")
    assert "Payment failed" in page(customer, f"/payments/order/{order['order_number']}")
    html = page(customer, f"/payments/{txn}")
    assert "Payment failed" in html and "Try again" in html and "No money was taken" in html
    assert "Download receipt" not in html
    assert customer.get(f"/payments/{txn}/receipt.pdf").status_code == 302
    assert q1(app, "SELECT COUNT(*) AS n FROM notifications WHERE kind = 'PAYMENT_FAILED'")[
        "n"] == 1
    # The failed attempt cannot be turned into a success.
    simulate(customer, txn, "success")
    assert payment_row(app, txn)["status"] == "FAILED"
    assert order_row(app, order)["payment_status"] == "UNPAID"

    # A new attempt succeeds; the failed one stays in the history.
    txn2 = start(customer, order)
    assert txn2 != txn
    complete(customer, txn2)
    assert payment_row(app, txn2)["status"] == "PAID"
    assert order_row(app, order)["payment_status"] == "PAID"
    assert payment_row(app, txn)["status"] == "FAILED"
    assert "Paid" in page(customer, f"/orders/{order['order_number']}")
    history = page(customer, "/payments")
    assert txn in history and txn2 in history
    assert stock_snapshot(app) == before
    assert demo == []


def test_cancelled_simulation_changes_nothing(app, demo, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    before = stock_snapshot(app)
    txn = start(customer, order)
    response = simulate(customer, txn, "cancel")
    assert response.headers["Location"].endswith(f"/payments/order/{order['order_number']}")
    row = payment_row(app, txn)
    assert (row["status"], row["paid_at"], row["failure_reason"]) == ("PENDING", None, None)
    assert order_row(app, order)["payment_status"] == "UNPAID"
    html = page(customer, f"/payments/order/{order['order_number']}")
    assert "Payment cancelled" in html and "Unpaid" in html
    status = page(customer, f"/payments/{txn}")
    assert "Payment pending" in status and "Continue payment" in status
    # Paying again reopens the same attempt rather than creating another one.
    assert start(customer, order) == txn
    assert q1(app, "SELECT COUNT(*) AS n FROM payments")["n"] == 1
    assert stock_snapshot(app) == before
    # ... and it can still be completed.
    complete(customer, txn)
    assert payment_row(app, txn)["status"] == "PAID"
    assert order_row(app, order)["payment_status"] == "PAID"


def test_payment_is_refused_once_the_order_is_closed(app, demo, client, maker, distributor,
                                                     dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    with app.app_context():
        from database.db import execute
        execute("UPDATE orders SET status = 'CANCELLED' WHERE id = %s", (order["id"],))
    complete(customer, txn)
    assert payment_row(app, txn)["status"] == "PENDING"
    assert order_row(app, order)["payment_status"] == "UNPAID"
    assert customer.post(f"/payments/{txn}/simulate/approve").status_code == 404


# =========================================================================================
# Dealer -> manufacturer, and history kept apart by flow
# =========================================================================================
def test_dealer_pays_manufacturer_and_histories_stay_separate(app, demo, client, maker,
                                                              distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, purchase = delivered_to_distributor(app, client, dist, maker, 3)
    dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert "Proceed to Payment" in page(dist, f"/orders/{purchase['order_number']}")
    before = stock_snapshot(app)
    txn = start(dist, purchase)
    complete(dist, txn)
    row = payment_row(app, txn)
    assert (row["flow"], row["payer_role"], row["payee_id"], row["status"], row["method"]) == (
        "DEALER_TO_MANUFACTURER", "DISTRIBUTOR", maker["id"], "PAID", "DEMO")
    assert order_row(app, purchase)["payment_status"] == "PAID"
    assert stock_snapshot(app) == before   # the delivered stock is not counted twice

    sale = confirmed_customer_order(app, client, maker, dist, dist_user, customer,
                                    product=product)
    txn2 = start(customer, sale)
    complete(customer, txn2)

    dealer_page = page(dist, "/payments")
    assert "DEMO / SIMULATED" in dealer_page
    to_makers = dealer_page[dealer_page.index("Payments to manufacturers"):
                            dealer_page.index("Payments from customers")]
    from_customers = dealer_page[dealer_page.index("Payments from customers"):]
    assert txn in to_makers and txn2 not in to_makers
    assert txn2 in from_customers and txn not in from_customers
    maker_page = page(client, "/payments")
    assert "Payments from dealers" in maker_page and txn in maker_page and txn2 not in maker_page
    customer_page = page(customer, "/payments")
    assert "Payments to dealers" in customer_page and txn2 in customer_page
    assert txn not in customer_page
    assert client.get(f"/payments/{txn}").status_code == 200
    assert client.get(f"/payments/{txn2}").status_code == 404


# =========================================================================================
# Refunds (simulated)
# =========================================================================================
def test_refund_request_rejection_and_approval(app, demo, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    complete(customer, txn)

    customer.post(f"/payments/{txn}/refund", data={"reason": ""})
    assert payment_row(app, txn)["refund_status"] is None
    customer.post(f"/payments/{txn}/refund", data={"reason": "Wrong shade delivered"})
    assert payment_row(app, txn)["refund_status"] == "REQUESTED"
    assert order_row(app, order)["payment_status"] == "REFUND_REQUESTED"
    assert "Review refund request" in page(dist, f"/orders/{order['order_number']}")
    assert customer.post(f"/payments/{txn}/refund/approve").status_code == 403
    dist.post(f"/payments/{txn}/refund/reject", data={"response": ""})
    assert payment_row(app, txn)["refund_status"] == "REQUESTED"
    dist.post(f"/payments/{txn}/refund/reject", data={"response": "Shade matches the order"})
    row = payment_row(app, txn)
    assert (row["refund_status"], row["refund_response"]) == ("REJECTED",
                                                              "Shade matches the order")
    assert order_row(app, order)["payment_status"] == "PAID"
    assert "Refund rejected" in page(customer, f"/payments/{txn}")

    product_id = q1(app, "SELECT product_id FROM order_items WHERE order_id = %s",
                    (order["id"],))["product_id"]
    order2 = confirmed_customer_order(app, client, maker, dist, dist_user, customer, packs=1,
                                      product={"id": product_id})
    txn2 = start(customer, order2)
    complete(customer, txn2)
    customer.post(f"/payments/{txn2}/refund", data={"reason": "Ordered twice"})
    dist.post(f"/payments/{txn2}/refund/approve")
    row = payment_row(app, txn2)
    assert row["refund_status"] == "REFUNDED"
    assert re.fullmatch(r"DEMO-RFD-\d{14}-[0-9A-F]{8}", row["gateway_refund_id"])
    assert order_row(app, order2)["payment_status"] == "REFUNDED"
    assert "Refunded" in page(customer, f"/payments/{txn2}")
    assert demo == []


# =========================================================================================
# Access rules
# =========================================================================================
def test_only_the_payer_pays_and_only_the_parties_see_a_payment(app, actions, demo, client,
                                                               maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    other, _ = second_customer(app, actions)
    url = f"/payments/order/{order['order_number']}"
    assert other.get(url).status_code == 404
    assert other.post(f"{url}/start").status_code == 404
    assert dist.get(url).status_code == 404           # the seller does not pay
    assert client.get(url).status_code == 403         # manufacturers never pay

    txn = start(customer, order)
    for path in (f"/payments/{txn}", f"/payments/{txn}/checkout"):
        assert other.get(path).status_code == 404, path
    # Nobody else can run an outcome on this payment; the seller cannot either.
    for outcome in ("success", "failure", "cancel"):
        assert other.post(f"/payments/{txn}/simulate/{outcome}").status_code == 404
        assert dist.post(f"/payments/{txn}/simulate/{outcome}").status_code == 404
    assert payment_row(app, txn)["status"] == "PENDING"
    complete(customer, txn)
    assert other.get(f"/payments/{txn}/receipt.pdf").status_code == 404
    assert other.post(f"/payments/{txn}/refund", data={"reason": "x"}).status_code == 404
    assert payment_row(app, txn)["refund_status"] is None
    anonymous = app.test_client()
    assert anonymous.get("/payments").status_code == 302
    assert anonymous.post(f"/payments/{txn}/simulate/success").status_code == 302

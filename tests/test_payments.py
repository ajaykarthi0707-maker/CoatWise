"""Online payments (Razorpay test mode): the shared payment page, server-side
signature verification, success / failure / pending pages, payment history kept
apart by flow, receipts, refunds and access rules. Razorpay itself is replaced
by a small fake, so no network call is made.
Run with:  python -m pytest -v tests/test_payments.py"""
import hashlib
import hmac
import re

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

SECRET = "test_secret_for_signatures"


class FakeRazorpay:
    """Just enough of the Razorpay REST API for the payment flow."""

    def __init__(self):
        self.orders, self.payments, self.refunds, self.calls = {}, {}, [], []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "POST" and path == "/orders":
            oid = f"order_T{len(self.orders) + 1:04d}"
            self.orders[oid] = dict(body, id=oid)
            return self.orders[oid]
        m = re.fullmatch(r"/orders/(\w+)/payments", path)
        if m:
            return {"items": [p for p in self.payments.values() if p["order_id"] == m[1]]}
        m = re.fullmatch(r"/payments/(\w+)(/capture|/refund)?", path)
        if m:
            p = self.payments[m[1]]
            if m[2] == "/capture":
                p["status"] = "captured"
            if m[2] == "/refund":
                self.refunds.append((m[1], body["amount"]))
                return {"id": f"rfnd_{len(self.refunds)}", "amount": body["amount"]}
            return dict(p)
        raise AssertionError(f"unexpected gateway call {method} {path}")

    def pay(self, gateway_order_id, *, amount=None, status="captured", method="upi"):
        pid = f"pay_T{len(self.payments) + 1:04d}"
        order = self.orders[gateway_order_id]
        self.payments[pid] = {"id": pid, "order_id": gateway_order_id, "status": status,
                              "amount": order["amount"] if amount is None else amount,
                              "currency": "INR", "method": method,
                              "error_description": "Card declined (test)"}
        return pid


def sign(gateway_order_id, payment_id, secret=SECRET):
    return hmac.new(secret.encode(), f"{gateway_order_id}|{payment_id}".encode(),
                    hashlib.sha256).hexdigest()


@pytest.fixture()
def gateway(app, monkeypatch):
    app.config.update(RAZORPAY_KEY_ID="rzp_test_coatwise", RAZORPAY_KEY_SECRET=SECRET,
                      PAYMENT_TAX_PERCENT="18")
    fake = FakeRazorpay()
    monkeypatch.setattr(payments, "_gateway", fake)
    return fake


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


def complete(app, gateway, payer, transaction_id, **pay):
    row = payment_row(app, transaction_id)
    pid = gateway.pay(row["gateway_order_id"], **pay)
    response = payer.post(f"/payments/{transaction_id}/verify", data={
        "razorpay_order_id": row["gateway_order_id"], "razorpay_payment_id": pid,
        "razorpay_signature": sign(row["gateway_order_id"], pid)})
    assert response.status_code == 302
    return pid


# =========================================================================================
# The payment page
# =========================================================================================
def test_payment_page_shows_amounts_and_waits_for_confirmation(app, gateway, client, maker,
                                                               distributor, dealer):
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
                 "GST (18%)", "1,944.00", "Amount payable", "12,744.00", "UPI",
                 "net banking", "Test Mode"):
        assert text in html, text


def test_payment_page_explains_missing_or_live_keys(app, gateway, client, maker, distributor,
                                                    dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    url = f"/payments/order/{order['order_number']}"
    app.config.update(RAZORPAY_KEY_ID="", RAZORPAY_KEY_SECRET="")
    assert "Online payment is not set up yet." in page(customer, url)
    app.config.update(RAZORPAY_KEY_ID="rzp_live_realkey", RAZORPAY_KEY_SECRET="x")
    assert "Only Razorpay Test Mode keys" in page(customer, url)
    customer.post(f"{url}/start")
    assert q1(app, "SELECT COUNT(*) AS n FROM payments")["n"] == 0


# =========================================================================================
# Customer -> dealer: success, signature check, receipt
# =========================================================================================
def test_customer_pays_dealer_after_server_side_verification(app, gateway, client, maker,
                                                             distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    row = payment_row(app, txn)
    assert (row["status"], row["flow"], row["payer_role"], row["payee_id"]) == (
        "PENDING", "CUSTOMER_TO_DEALER", "DEALER", dist_user["id"])
    assert (str(row["subtotal"]), str(row["tax_amount"]), str(row["amount"])) == (
        "10800.00", "1944.00", "12744.00")
    assert gateway.orders[row["gateway_order_id"]]["amount"] == 1274400  # paise
    assert re.fullmatch(r"TXN\d{14}[0-9A-F]{8}", txn)

    # The checkout page opens Razorpay; the secret never reaches the browser.
    response = customer.get(f"/payments/{txn}/checkout")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "https://checkout.razorpay.com" in response.headers["Content-Security-Policy"]
    assert row["gateway_order_id"] in html and "rzp_test_coatwise" in html
    assert SECRET not in html
    # Other pages keep the strict policy.
    assert "razorpay" not in customer.get("/dealer/products").headers["Content-Security-Policy"]

    # A forged success (bad signature) is refused and nothing is marked paid.
    pid = gateway.pay(row["gateway_order_id"])
    customer.post(f"/payments/{txn}/verify", data={
        "razorpay_order_id": row["gateway_order_id"], "razorpay_payment_id": pid,
        "razorpay_signature": sign(row["gateway_order_id"], pid, secret="wrong")})
    assert payment_row(app, txn)["status"] == "FAILED"
    assert order_row(app, order)["payment_status"] == "UNPAID"
    assert "Payment failed" in page(customer, f"/payments/{txn}")

    # A new attempt, correctly signed and confirmed with Razorpay, succeeds.
    txn2 = start(customer, order)
    assert txn2 != txn
    complete(app, gateway, customer, txn2, method="card")
    paid = payment_row(app, txn2)
    assert (paid["status"], paid["method"], order_row(app, order)["payment_status"]) == (
        "PAID", "card", "PAID")
    html = page(customer, f"/payments/{txn2}")
    assert "Payment successful" in html and "Download receipt" in html
    assert "Proceed to Payment" not in page(customer, f"/orders/{order['order_number']}")
    # A paid order cannot be paid again.
    customer.post(f"/payments/order/{order['order_number']}/start")
    assert q1(app, "SELECT COUNT(*) AS n FROM payments WHERE order_id = %s",
              (order["id"],))["n"] == 2

    receipt = customer.get(f"/payments/{txn2}/receipt.pdf")
    body = receipt.get_data()
    assert receipt.mimetype == "application/pdf" and body.startswith(b"%PDF")
    for text in (txn2, order["order_number"], "12,744.00", "1,944.00",
                 customer_user["company_name"]):
        assert text.encode() in body, text
    assert dist.get(f"/payments/{txn2}/receipt.pdf").status_code == 200  # payee too
    # The invoice now shows the GST that was paid.
    invoice = customer.get(f"/orders/{order['order_number']}/invoice.pdf").get_data()
    assert b"12,744.00" in invoice and b"GST" in invoice


def test_gateway_payment_must_match_the_order(app, gateway, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    complete(app, gateway, customer, txn, amount=100)  # signed, but for 1 rupee
    assert payment_row(app, txn)["status"] == "FAILED"
    assert order_row(app, order)["payment_status"] == "UNPAID"


# =========================================================================================
# Pending and failed payments
# =========================================================================================
def test_pending_payment_can_be_checked_and_failed_one_retried(app, gateway, client, maker,
                                                               distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    # The checkout window was closed: the payment stays pending.
    html = page(customer, f"/payments/{txn}")
    assert "Payment pending" in html and "Check status" in html
    # Reopening the payment reuses the same gateway order.
    assert start(customer, order) == txn
    assert sum(1 for c in gateway.calls if c == ("POST", "/orders")) == 1

    # The browser reports a failure: recorded, the order stays unpaid, retry offered.
    customer.post(f"/payments/{txn}/failed", data={"reason": "Card declined (test)"})
    html = page(customer, f"/payments/{txn}")
    assert "Payment failed" in html and "Card declined (test)" in html and "Try again" in html

    # A new attempt paid at Razorpay but never confirmed by the browser: "Check status"
    # asks Razorpay on the server and marks it paid.
    txn2 = start(customer, order)
    gateway.pay(payment_row(app, txn2)["gateway_order_id"], status="authorized")
    customer.post(f"/payments/{txn2}/check")
    assert payment_row(app, txn2)["status"] == "PAID"
    assert order_row(app, order)["payment_status"] == "PAID"
    # A failure report cannot undo a verified payment.
    customer.post(f"/payments/{txn2}/failed", data={"reason": "fake"})
    assert payment_row(app, txn2)["status"] == "PAID"


# =========================================================================================
# Dealer -> manufacturer, and history kept apart by flow
# =========================================================================================
def test_dealer_pays_manufacturer_and_histories_stay_separate(app, gateway, client, maker,
                                                              distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    # The dealer's purchase from the manufacturer (delivered, not yet paid).
    product, _, purchase = delivered_to_distributor(app, client, dist, maker, 3)
    dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert "Proceed to Payment" in page(dist, f"/orders/{purchase['order_number']}")
    txn = start(dist, purchase)
    complete(app, gateway, dist, txn)
    row = payment_row(app, txn)
    assert (row["flow"], row["payer_role"], row["payee_id"], row["status"]) == (
        "DEALER_TO_MANUFACTURER", "DISTRIBUTOR", maker["id"], "PAID")

    sale = confirmed_customer_order(app, client, maker, dist, dist_user, customer,
                                    product=product)
    txn2 = start(customer, sale)
    complete(app, gateway, customer, txn2)

    dealer_page = page(dist, "/payments")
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
    # The manufacturer can open the dealer's payment, but not the customer's.
    assert client.get(f"/payments/{txn}").status_code == 200
    assert client.get(f"/payments/{txn2}").status_code == 404


# =========================================================================================
# Refunds
# =========================================================================================
def test_refund_request_rejection_and_approval(app, gateway, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer)
    txn = start(customer, order)
    pid = complete(app, gateway, customer, txn)

    customer.post(f"/payments/{txn}/refund", data={"reason": ""})
    assert payment_row(app, txn)["refund_status"] is None
    customer.post(f"/payments/{txn}/refund", data={"reason": "Wrong shade delivered"})
    assert payment_row(app, txn)["refund_status"] == "REQUESTED"
    assert order_row(app, order)["payment_status"] == "REFUND_REQUESTED"
    assert "Review refund request" in page(dist, f"/orders/{order['order_number']}")
    # The payer cannot approve their own refund.
    assert customer.post(f"/payments/{txn}/refund/approve").status_code == 403
    # Rejecting needs a reason.
    dist.post(f"/payments/{txn}/refund/reject", data={"response": ""})
    assert payment_row(app, txn)["refund_status"] == "REQUESTED"
    dist.post(f"/payments/{txn}/refund/reject", data={"response": "Shade matches the order"})
    row = payment_row(app, txn)
    assert (row["refund_status"], row["refund_response"]) == ("REJECTED",
                                                              "Shade matches the order")
    assert order_row(app, order)["payment_status"] == "PAID"
    assert "Refund rejected" in page(customer, f"/payments/{txn}")

    # Another order: the refund is approved and sent through Razorpay.
    product_id = q1(app, "SELECT product_id FROM order_items WHERE order_id = %s",
                    (order["id"],))["product_id"]
    order2 = confirmed_customer_order(app, client, maker, dist, dist_user, customer, packs=1,
                                      product={"id": product_id})
    txn2 = start(customer, order2)
    pid2 = complete(app, gateway, customer, txn2)
    customer.post(f"/payments/{txn2}/refund", data={"reason": "Ordered twice"})
    dist.post(f"/payments/{txn2}/refund/approve")
    row = payment_row(app, txn2)
    assert (row["refund_status"], row["gateway_refund_id"]) == ("REFUNDED", "rfnd_1")
    assert gateway.refunds == [(pid2, 637200)] and pid != pid2
    assert order_row(app, order2)["payment_status"] == "REFUNDED"
    assert "Refunded" in page(customer, f"/payments/{txn2}")


# =========================================================================================
# Access rules
# =========================================================================================
def test_only_the_payer_pays_and_only_the_parties_see_a_payment(app, actions, gateway, client,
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
    row = payment_row(app, txn)
    pid = gateway.pay(row["gateway_order_id"])
    for path in (f"/payments/{txn}", f"/payments/{txn}/checkout"):
        assert other.get(path).status_code == 404, path
    # Someone else cannot complete (or fail) this payment, even with a valid signature.
    assert other.post(f"/payments/{txn}/verify", data={
        "razorpay_order_id": row["gateway_order_id"], "razorpay_payment_id": pid,
        "razorpay_signature": sign(row["gateway_order_id"], pid)}).status_code == 404
    assert other.post(f"/payments/{txn}/failed").status_code == 404
    assert payment_row(app, txn)["status"] == "PENDING"
    complete_pid = gateway.pay(row["gateway_order_id"])
    customer.post(f"/payments/{txn}/verify", data={
        "razorpay_order_id": row["gateway_order_id"], "razorpay_payment_id": complete_pid,
        "razorpay_signature": sign(row["gateway_order_id"], complete_pid)})
    assert other.get(f"/payments/{txn}/receipt.pdf").status_code == 404
    assert other.post(f"/payments/{txn}/refund", data={"reason": "x"}).status_code == 404
    assert payment_row(app, txn)["refund_status"] is None
    # Signed out: sent to the login page.
    anonymous = app.test_client()
    assert anonymous.get("/payments").status_code == 302

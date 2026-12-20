"""Dealer Payment Tracking & Receivables (manufacturer <- dealer).

A dealer is the internal DISTRIBUTOR role. Covers the automatic payment record
on delivery, pending display, dealer submission, verification by the
manufacturer (or Admin), partial payments, automatic PAID status, outstanding
balance, no overpayment, history, receipts and the PDF report, and the link
with the existing demo checkout.
"""
import re
from decimal import Decimal

import pytest

from database import db
from modules import receivables
from tests.conftest import ADMIN_EMAIL
from tests.test_phase3 import _sign_in, maker, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import q1, qall
from tests.test_phase6 import (TRANSPORT, accepted_order, act, delivered_to_distributor,  # noqa: F401
                               distributor, stocked)

INVOICE_TOTAL = Decimal("14730.00")  # 3 packs of 20 L at 4,910


# --- Helpers --------------------------------------------------------------------------
def receivable(app, order):
    return q1(app, "SELECT * FROM receivables WHERE order_id = %s", (order["id"],))


def invoice_of(order):
    return "INV-" + order["order_number"].split("-", 1)[1]


def submit(dist, order, amount, reference="UTR123456", expected=302, **extra):
    data = {"invoice_number": invoice_of(order), "amount": str(amount),
            "payment_reference": reference, **extra}
    response = dist.post("/invoices/pay", data=data)
    assert response.status_code == expected, response.get_data(as_text=True)[-800:]
    return response


def payments_of(app, order):
    return qall(app, "SELECT p.* FROM receivable_payments p JOIN receivables r "
                     "ON r.id = p.receivable_id WHERE r.order_id = %s ORDER BY p.id", (order["id"],))


def verify(client, receipt, expected=302):
    response = client.post(f"/receivables/payments/{receipt}/verify")
    assert response.status_code == expected
    return response


def delivered(app, client, distributor, maker):
    dist, _ = distributor
    _, _, order = delivered_to_distributor(app, client, dist, maker)
    return dist, order


# =========================================================================================
# Automatic payment record on delivery
# =========================================================================================
def test_delivery_creates_one_pending_payment_record(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, _ = stocked(client)
    order = accepted_order(client, dist, maker, product, 3)
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    assert receivable(app, order) is None  # not before delivery
    act(client, order, "dispatch", method="put", status="DELIVERED")

    row = receivable(app, order)
    assert row["invoice_number"] == invoice_of(order)
    assert row["invoice_amount"] == INVOICE_TOTAL and row["amount_received"] == 0
    assert row["status"] == "PENDING" and row["delivered_at"] is not None
    assert (row["manufacturer_id"], row["dealer_id"]) == (maker["id"], dist_user["id"])

    # Never a second record for the same order / invoice.
    with app.app_context():
        order_row = db.query_one("SELECT * FROM orders WHERE id = %s", (order["id"],))
        receivables.create_for_order(order_row)
        receivables.sync_delivered()
    assert q1(app, "SELECT COUNT(*) AS n FROM receivables")["n"] == 1


def test_orders_delivered_before_the_feature_get_their_record(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    with app.app_context():
        db.execute("DELETE FROM receivables")
    html = client.get("/receivables").get_data(as_text=True)
    assert invoice_of(order) in html
    client.get("/receivables")
    assert q1(app, "SELECT COUNT(*) AS n FROM receivables")["n"] == 1


def test_manufacturer_dashboard_and_table(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    html = client.get("/receivables").get_data(as_text=True)
    for text in ("Total amount to receive", "Total amount received", "Total pending amount",
                 "Pending / paid invoices", "Invoice Number", "Dealer Name", "Order ID",
                 "Invoice Amount", "Amount Received", "Balance Amount", "Payment Date",
                 "Payment Status", "View Details", invoice_of(order), order["order_number"],
                 "₹14,730.00", "Pending"):
        assert text in html, text
    assert "1 / 0" in html  # one pending invoice, none paid
    pending_only = client.get("/receivables?status=PAID").get_data(as_text=True)
    assert "No invoices match these filters" in pending_only


# =========================================================================================
# Dealer submission, verification, partial and full payment
# =========================================================================================
def test_partial_then_full_payment(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    page = dist.get("/invoices").get_data(as_text=True)
    assert invoice_of(order) in page and "Submit a payment" in page
    dash = dist.get("/dashboard/distributor").get_data(as_text=True)
    assert "Outstanding invoices from manufacturers" in dash and invoice_of(order) in dash

    submit(dist, order, "10000", "UTR-0001")
    first = payments_of(app, order)[0]
    assert first["status"] == "SUBMITTED" and first["receipt_number"].startswith("RCP-")
    row = receivable(app, order)
    assert row["amount_received"] == 0 and row["status"] == "PENDING"  # not counted yet
    assert "₹10,000.00 to verify" in client.get("/receivables").get_data(as_text=True)

    verify(client, first["receipt_number"])
    row = receivable(app, order)
    assert row["amount_received"] == Decimal("10000.00") and row["status"] == "PARTIALLY_PAID"
    assert row["invoice_amount"] - row["amount_received"] == Decimal("4730.00")
    assert row["last_payment_at"] is not None
    assert q1(app, "SELECT payment_status FROM orders WHERE id = %s",
              (order["id"],))["payment_status"] == "UNPAID"

    submit(dist, order, "4730", "UTR-0002")
    second = payments_of(app, order)[1]
    verify(client, second["receipt_number"])
    row = receivable(app, order)
    assert row["amount_received"] == INVOICE_TOTAL and row["status"] == "PAID"
    assert q1(app, "SELECT payment_status FROM orders WHERE id = %s",
              (order["id"],))["payment_status"] == "PAID"
    detail = client.get(f"/receivables/{invoice_of(order)}").get_data(as_text=True)
    assert "UTR-0001" in detail and "UTR-0002" in detail and "Paid" in detail
    # Nothing more can be paid.
    response = submit(dist, order, "1", expected=400)
    assert "already paid in full" in response.get_data(as_text=True)


def test_specification_example_25000(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    with app.app_context():
        db.execute("UPDATE receivables SET invoice_amount = 25000 WHERE order_id = %s",
                   (order["id"],))
    submit(dist, order, "10000")
    verify(client, payments_of(app, order)[0]["receipt_number"])
    row = receivable(app, order)
    assert row["status"] == "PARTIALLY_PAID"
    assert row["invoice_amount"] - row["amount_received"] == Decimal("15000.00")
    submit(dist, order, "15000")
    verify(client, payments_of(app, order)[1]["receipt_number"])
    row = receivable(app, order)
    assert row["status"] == "PAID" and row["invoice_amount"] - row["amount_received"] == 0


def test_payments_cannot_exceed_the_outstanding_balance(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    too_much = submit(dist, order, "14730.01", expected=400)
    assert "cannot be more than the outstanding balance" in too_much.get_data(as_text=True)
    submit(dist, order, "10000")
    # The 10,000 waiting for verification is reserved: at most 4,730 more.
    again = submit(dist, order, "5000", expected=400)
    assert "at most ₹4,730.00" in again.get_data(as_text=True)
    assert len(payments_of(app, order)) == 1


@pytest.mark.parametrize("field, value, message", [
    ("amount", "0", "Payment amount"), ("amount", "abc", "Payment amount"),
    ("amount", "-5", "Payment amount"), ("payment_reference", "", "payment reference"),
    ("payment_date", "2999-01-01", "cannot be in the future"),
])
def test_invalid_submissions_are_rejected(app, client, maker, distributor, field, value, message):
    dist, order = delivered(app, client, distributor, maker)
    data = {"invoice_number": invoice_of(order), "amount": "100", "payment_reference": "R1"}
    data[field] = value
    response = dist.post("/invoices/pay", data=data)
    assert response.status_code == 400 and message in response.get_data(as_text=True)
    assert not payments_of(app, order)


def test_rejected_payments_are_not_counted(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    submit(dist, order, "5000")
    receipt = payments_of(app, order)[0]["receipt_number"]
    assert client.post(f"/receivables/payments/{receipt}/reject",
                       data={"reason": ""}).status_code == 302
    assert payments_of(app, order)[0]["status"] == "SUBMITTED"  # a reason is required
    client.post(f"/receivables/payments/{receipt}/reject", data={"reason": "Not in bank statement"})
    p = payments_of(app, order)[0]
    assert p["status"] == "REJECTED" and p["reject_reason"] == "Not in bank statement"
    assert receivable(app, order)["amount_received"] == 0
    # The dealer can submit again, and a rejected payment cannot be verified later.
    submit(dist, order, "14730")
    verify(client, receipt)
    assert receivable(app, order)["amount_received"] == 0
    assert "already rejected" in client.get("/receivables").get_data(as_text=True)


def test_a_payment_is_verified_only_once(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    submit(dist, order, "1000")
    receipt = payments_of(app, order)[0]["receipt_number"]
    verify(client, receipt)
    verify(client, receipt)
    assert receivable(app, order)["amount_received"] == Decimal("1000.00")


# =========================================================================================
# Who may do what
# =========================================================================================
def test_access_rules(app, client, maker, distributor, rival, actions):
    dist, order = delivered(app, client, distributor, maker)
    submit(dist, order, "1000")
    receipt = payments_of(app, order)[0]["receipt_number"]
    other_maker, _ = rival
    # A dealer cannot verify; another manufacturer sees nothing.
    assert dist.post(f"/receivables/payments/{receipt}/verify").status_code == 403
    assert other_maker.post(f"/receivables/payments/{receipt}/verify").status_code == 404
    assert other_maker.get(f"/receivables/{invoice_of(order)}").status_code == 404
    assert invoice_of(order) not in other_maker.get("/receivables").get_data(as_text=True)
    # Another dealer cannot pay or see this invoice.
    stranger = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "other-dealer@example.com", client=stranger)
    response = stranger.post("/invoices/pay", data={
        "invoice_number": invoice_of(order), "amount": "10", "payment_reference": "X"})
    assert response.status_code == 400 and "Select one of your invoices" in \
        response.get_data(as_text=True)
    assert stranger.get(f"/invoices/{invoice_of(order)}").status_code == 404
    assert stranger.get(f"/receivables/payments/{receipt}/receipt.pdf").status_code == 404
    assert receivable(app, order)["amount_received"] == 0

    # An authorized Admin can verify.
    admin = app.test_client()
    actions.create_admin()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=admin).status_code == 302
    assert invoice_of(order) in admin.get("/receivables").get_data(as_text=True)
    verify(admin, receipt)
    assert receivable(app, order)["status"] == "PARTIALLY_PAID"


# =========================================================================================
# History, receipts and reports
# =========================================================================================
def test_receipts_and_reports(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    submit(dist, order, "4000", "UTR-RCPT")
    receipt = payments_of(app, order)[0]["receipt_number"]
    # No receipt before verification.
    assert dist.get(f"/receivables/payments/{receipt}/receipt.pdf").status_code == 302
    verify(client, receipt)
    for who in (dist, client):
        pdf = who.get(f"/receivables/payments/{receipt}/receipt.pdf")
        assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")
        assert receipt.encode() in pdf.data and b"UTR-RCPT" in pdf.data
        assert b"Payment confirmation receipt" in pdf.data and b"Rs 10,730.00" in pdf.data

    history = dist.get("/invoices").get_data(as_text=True)
    assert "My payment history" in history and receipt in history and "Verified" in history
    report = client.get("/receivables/report.pdf")
    assert report.status_code == 200 and report.data.startswith(b"%PDF")
    assert b"Dealer Payments & Receivables Report" in report.data
    assert invoice_of(order).encode() in report.data and b"UTR-RCPT" in report.data


# =========================================================================================
# The existing demo checkout
# =========================================================================================
def test_order_paid_at_checkout_is_already_paid(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = stocked(client)
    order = accepted_order(client, dist, maker, product, 3)
    start = dist.post(f"/payments/order/{order['order_number']}/start")
    txn = re.search(r"/payments/(TXN\w+)/checkout", start.headers["Location"])[1]
    dist.post(f"/payments/{txn}/simulate/success")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")

    row = receivable(app, order)
    assert row["status"] == "PAID" and row["amount_received"] == INVOICE_TOTAL
    paid = payments_of(app, order)
    assert len(paid) == 1 and paid[0]["source"] == "CHECKOUT" and paid[0]["payment_reference"] == txn
    assert "Submit a payment" not in dist.get(f"/invoices/{invoice_of(order)}").get_data(as_text=True)


def test_checkout_closes_once_instalments_start(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    submit(dist, order, "1000")
    page = dist.get(f"/payments/order/{order['order_number']}").get_data(as_text=True)
    assert "being paid in instalments" in page
    assert dist.post(f"/payments/order/{order['order_number']}/start").status_code == 302
    assert q1(app, "SELECT COUNT(*) AS n FROM payments")["n"] == 0


def test_checkout_after_delivery_settles_the_invoice(app, client, maker, distributor):
    dist, order = delivered(app, client, distributor, maker)
    start = dist.post(f"/payments/order/{order['order_number']}/start")
    txn = re.search(r"/payments/(TXN\w+)/checkout", start.headers["Location"])[1]
    dist.post(f"/payments/{txn}/simulate/success")
    row = receivable(app, order)
    assert row["status"] == "PAID" and row["amount_received"] == INVOICE_TOTAL


def test_navigation(app, client, maker, distributor):
    dist, _ = distributor
    assert 'href="/invoices"' in dist.get("/payments").get_data(as_text=True)
    html = client.get("/receivables").get_data(as_text=True)
    assert "Dealer Receivables" in html

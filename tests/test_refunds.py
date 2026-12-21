"""Return and refund management.

    Customer -> Dealer          the dealer receives, inspects and refunds
    Dealer   -> Manufacturer    the manufacturer receives, inspects and refunds

Covers: full and partial refunds, Cash / UPI / Bank transfer, pending and
failed refunds, duplicate refunds, refunds above what was paid, sellable,
damaged, expired and opened packs, the refund receipt PDF, the refund
dashboard and who may do what. Run with:
    python -m pytest -v tests/test_refunds.py
"""
import re
from datetime import date, timedelta
from decimal import Decimal

import pytest

from database import db
from tests.test_phase3 import _sign_in, maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1, qall
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    dealer,
    delivered_to_distributor,
    distributor,
)
from tests.test_stage5_6 import flashes, order_status, page


# --- Helpers ----------------------------------------------------------------------------------
def receive_and_inspect(seller, number, receive=True, sellable=0, quarantined=0, damaged=0,
                        expired=0, opened=0, note="Checked"):
    """Mark a return as received (optional) and record its inspection."""
    if receive:
        seller.post(f"/returns/{number}/receive")
    return seller.post(f"/returns/{number}/inspect", data={
        "qty_sellable": str(sellable), "qty_quarantined": str(quarantined),
        "qty_damaged": str(damaged), "qty_expired": str(expired),
        "opened_packs": str(opened), "inspection_note": note})


def request_return(buyer, app, order, packs, kind="RETURN", reason="Wrong shade"):
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (order["id"],))["id"]
    response = buyer.post("/returns/new", data={"item_id": item, "request_type": kind,
                                                "quantity": str(packs), "reason": reason})
    assert response.status_code == 302, response.get_data(as_text=True)[-600:]
    return re.search(r"(RET-\d+)", response.headers["Location"])[1]


def inspected(seller, buyer, app, order, packs, **counts):
    """An approved, received and inspected return of ``packs`` (all sellable unless given)."""
    number = request_return(buyer, app, order, packs)
    seller.post(f"/returns/{number}/approve")
    receive_and_inspect(seller, number, **(counts or {"sellable": packs}))
    assert return_row(app, number)["status"] == "INSPECTED", flashes(seller)
    return number


def return_row(app, number):
    return q1(app, "SELECT * FROM return_requests WHERE request_number = %s", (number,))


def approve_refund(seller, number, amount, note=""):
    response = seller.post(f"/returns/{number}/refund", data={"amount": str(amount), "note": note})
    assert response.status_code == 302
    match = re.search(r"/refunds/(RFD-\d+)", response.headers["Location"])
    return match[1] if match else None


def pay(seller, refund, method="UPI", reference="UPI-REF-001", confirm=True):
    data = {"method": method, "transaction_reference": reference}
    if confirm:
        data["confirm"] = "yes"
    return seller.post(f"/refunds/{refund}/pay", data=data)


def refund_row(app, number):
    return q1(app, "SELECT * FROM refunds WHERE refund_number = %s", (number,))


def free_dealer_packs(app, dist_id):
    return int(q1(app, "SELECT COALESCE(SUM(quantity_available), 0) AS n FROM distributor_stock "
                       "WHERE distributor_id = %s", (dist_id,))["n"])


def paid_customer_order(app, client, maker_user, dist, dist_user, customer, packs=2):
    """A customer order of 20 L packs at 5,400 each, paid at the demo checkout
    (subtotal 10,800 + 18 % GST = 12,744) and delivered."""
    from tests.test_payments import complete, confirmed_customer_order, start

    order = confirmed_customer_order(app, client, maker_user, dist, dist_user, customer, packs)
    complete(customer, start(customer, order))
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    customer.post(f"{url}/confirm-delivery")
    assert order_status(app, order) == "DELIVERED"
    return order


@pytest.fixture()
def paid(app, demo, client, maker, distributor, dealer):
    """(dealer client, dealer user, customer client, paid & delivered customer order)."""
    dist, dist_user = distributor
    customer, _ = dealer
    return dist, dist_user, customer, paid_customer_order(app, client, maker, dist, dist_user,
                                                          customer)


@pytest.fixture()
def demo(app, monkeypatch):
    from tests.test_payments import demo as payments_demo
    return payments_demo.__wrapped__(app, monkeypatch)


def dealer_order_partly_paid(app, client, maker_user, dist, paid_amount="4000"):
    """A dealer's order of 3 x 20 L (14,730) delivered, with ``paid_amount`` verified."""
    from tests.test_receivables import payments_of, submit, verify

    _, batch, order = delivered_to_distributor(app, client, dist, maker_user, 3)
    if paid_amount:
        submit(dist, order, paid_amount, "UTR-DEALER-1")
        verify(client, payments_of(app, order)[0]["receipt_number"])
    return batch, order


# =========================================================================================
# 1-2. Customer refunds: full and partial
# =========================================================================================
def test_1_full_customer_refund(app, client, paid):
    dist, dist_user, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    refund = approve_refund(dist, number, "5400")
    row = refund_row(app, refund)
    assert (row["status"], row["amount"], row["original_amount"], row["unit_price"]) == (
        "PENDING", Decimal("5400.00"), Decimal("5400.00"), Decimal("5400.00"))
    assert row["order_id"] == order["id"] and row["recipient_id"] != dist_user["id"]
    pay(dist, refund, "UPI", "UPI-778899")
    row = refund_row(app, refund)
    assert (row["status"], row["method"], row["transaction_reference"]) == (
        "PAID", "UPI", "UPI-778899")
    assert row["processed_by"] == dist_user["id"] and row["refund_date"] is not None
    assert return_row(app, number)["status"] == "COMPLETED"
    # The original checkout payment is not changed to hide the refund.
    payment = q1(app, "SELECT * FROM payments WHERE order_id = %s", (order["id"],))
    assert (payment["status"], payment["refund_status"], payment["amount"]) == (
        "PAID", None, Decimal("12744.00"))
    # The customer tracks it.
    html = page(customer, f"/refunds/{refund}")
    assert "Paid" in html and "₹5,400.00" in html and "Full refund" in html
    assert refund in page(customer, "/refunds")


def test_2_partial_customer_refund(app, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 2)
    refund = approve_refund(dist, number, "9000", note="Handling charge deducted")
    pay(dist, refund, "BANK_TRANSFER", "UTR-123456")
    row = refund_row(app, refund)
    assert (row["status"], row["amount"], row["original_amount"]) == (
        "PAID", Decimal("9000.00"), Decimal("10800.00"))
    assert "Partial refund" in page(customer, f"/refunds/{refund}")


def test_partial_quantity_returns_are_refunded_separately(app, client, paid):
    dist, _, customer, order = paid
    first = inspected(dist, customer, app, order, 1)
    pay(dist, approve_refund(dist, first, "5400"), "CASH", "")
    second = inspected(dist, customer, app, order, 1)
    pay(dist, approve_refund(dist, second, "5400"), "CASH", "")
    assert q1(app, "SELECT COUNT(*) AS n, SUM(amount) AS s FROM refunds WHERE order_id = %s "
                   "AND status = 'PAID'", (order["id"],)) == {"n": 2, "s": Decimal("10800.00")}
    # Both packs are claimed now: no third return of the same packs.
    item = q1(app, "SELECT id FROM order_items WHERE order_id = %s", (order["id"],))["id"]
    response = customer.post("/returns/new", data={"item_id": item, "request_type": "RETURN",
                                                   "quantity": "1", "reason": "Again"})
    assert response.status_code == 400


# =========================================================================================
# 3. Dealer refund from the manufacturer; 10. not more than was paid
# =========================================================================================
def test_3_and_10_dealer_refund_limited_to_what_was_paid(app, client, maker, distributor):
    dist, dist_user = distributor
    batch, order = dealer_order_partly_paid(app, client, maker, dist, "4000")
    maker_free = int(q1(app, "SELECT SUM(quantity_available) AS n FROM finished_goods_inventory "
                             "WHERE batch_id = %s", (batch["id"],))["n"])
    number = request_return(dist, app, order, 2, reason="Over-ordered")
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    assert free_dealer_packs(app, dist_user["id"]) == 1          # the packs left the dealer
    receive_and_inspect(client, number, receive=False, sellable=2)
    assert int(q1(app, "SELECT SUM(quantity_available) AS n FROM finished_goods_inventory "
                       "WHERE batch_id = %s", (batch["id"],))["n"]) == maker_free + 2

    # 2 x 4,910 = 9,820 returned, but only 4,000 was paid for the order.
    assert approve_refund(client, number, "5000") is None
    assert "remaining refundable amount" in flashes(client) and "₹4,000.00" in page(
        client, f"/returns/{number}")
    assert q1(app, "SELECT COUNT(*) AS n FROM refunds")["n"] == 0
    assert approve_refund(client, number, "9820.01") is None      # above the original amount
    refund = approve_refund(client, number, "4000")
    assert pay(client, refund, "BANK_TRANSFER", "NEFT-9911").status_code == 302
    row = refund_row(app, refund)
    assert (row["status"], row["flow"], row["recipient_id"]) == (
        "PAID", "DEALER_TO_MANUFACTURER", dist_user["id"])
    # The manufacturer's receivables keep the payment and show the refund apart.
    receivable = q1(app, "SELECT * FROM receivables WHERE order_id = %s", (order["id"],))
    assert receivable["amount_received"] == Decimal("4000.00")
    html = page(client, "/receivables")
    assert "₹4,000.00 refunded for returns" in html
    assert refund in page(client, f"/receivables/{receivable['invoice_number']}")
    assert "Paid" in page(dist, f"/refunds/{refund}")             # the dealer tracks it


def test_unpaid_order_has_nothing_to_refund_and_is_closed(app, client, maker, distributor):
    dist, _ = distributor
    _, order = dealer_order_partly_paid(app, client, maker, dist, paid_amount=None)
    number = request_return(dist, app, order, 1)
    client.post(f"/returns/{number}/approve")
    receive_and_inspect(client, number, sellable=1)
    assert approve_refund(client, number, "100") is None
    assert "Nothing is left to refund" in flashes(client)
    client.post(f"/returns/{number}/close")
    assert return_row(app, number)["status"] == "COMPLETED"


# =========================================================================================
# 4-6. Refund methods; 7. pending; 8. failed
# =========================================================================================
@pytest.mark.parametrize("method, reference", [("CASH", ""), ("UPI", "UPI-4455"),
                                               ("BANK_TRANSFER", "UTR-8800")])
def test_4_5_6_refund_methods(app, client, paid, method, reference):
    dist, _, customer, order = paid
    refund = approve_refund(dist, inspected(dist, customer, app, order, 1), "5400")
    assert pay(dist, refund, method, reference).status_code == 302
    row = refund_row(app, refund)
    assert (row["status"], row["method"], row["transaction_reference"]) == (
        "PAID", method, reference or None)


def test_reference_and_confirmation_are_required(app, client, paid):
    dist, _, customer, order = paid
    refund = approve_refund(dist, inspected(dist, customer, app, order, 1), "5400")
    pay(dist, refund, "UPI", "")
    assert "Enter the UPI transaction reference" in flashes(dist)
    pay(dist, refund, "CHEQUE", "X")
    assert "Choose the refund method" in flashes(dist)
    pay(dist, refund, "UPI", "UPI-1", confirm=False)
    assert "confirm the simulated refund payment" in flashes(dist)
    assert refund_row(app, refund)["status"] == "PENDING"


def test_7_pending_refund(app, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    refund = approve_refund(dist, number, "5400")
    assert refund_row(app, refund)["status"] == "PENDING"
    assert return_row(app, number)["status"] == "INSPECTED"     # not completed until paid
    html = page(customer, "/refunds")
    assert refund in html and "Pending" in html
    assert customer.get(f"/refunds/{refund}/receipt.pdf").status_code == 302  # no receipt yet


def test_8_failed_refund_can_be_paid_again(app, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    refund = approve_refund(dist, number, "5400")
    dist.post(f"/refunds/{refund}/fail", data={"failure_reason": ""})
    assert refund_row(app, refund)["status"] == "PENDING"
    dist.post(f"/refunds/{refund}/fail", data={"failure_reason": "UPI ID not found"})
    row = refund_row(app, refund)
    assert (row["status"], row["failure_reason"]) == ("FAILED", "UPI ID not found")
    assert return_row(app, number)["status"] == "INSPECTED"
    assert "Failed" in page(customer, f"/refunds/{refund}")
    pay(dist, refund, "BANK_TRANSFER", "UTR-RETRY")
    assert refund_row(app, refund)["status"] == "PAID"
    assert return_row(app, number)["status"] == "COMPLETED"
    history = [r["status"] for r in qall(app, "SELECT status FROM refund_events WHERE refund_id = %s "
                                              "ORDER BY id", (row["id"],))]
    assert history == ["PENDING", "FAILED", "PAID"]
    dist.post(f"/refunds/{refund}/fail", data={"failure_reason": "late"})
    assert refund_row(app, refund)["status"] == "PAID"              # a paid refund stays paid


# =========================================================================================
# 9. Duplicates
# =========================================================================================
def test_9_duplicate_refunds_are_prevented(app, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    refund = approve_refund(dist, number, "5400")
    assert approve_refund(dist, number, "5400") is None
    assert "already exists" in flashes(dist)
    pay(dist, refund, "UPI", "UPI-1")
    pay(dist, refund, "UPI", "UPI-2")
    assert "cannot be paid twice" in flashes(dist)
    assert refund_row(app, refund)["transaction_reference"] == "UPI-1"
    assert q1(app, "SELECT COUNT(*) AS n FROM refunds")["n"] == 1
    # The whole checkout payment can no longer be refunded on top.
    txn = q1(app, "SELECT transaction_id FROM payments WHERE order_id = %s",
              (order["id"],))["transaction_id"]
    customer.post(f"/payments/{txn}/refund", data={"reason": "Refund everything"})
    assert q1(app, "SELECT refund_status FROM payments WHERE transaction_id = %s",
              (txn,))["refund_status"] is None


def test_refund_needs_received_and_inspected_packs(app, client, paid):
    dist, _, customer, order = paid
    number = request_return(customer, app, order, 1)
    assert approve_refund(dist, number, "100") is None              # pending request
    dist.post(f"/returns/{number}/approve")
    assert approve_refund(dist, number, "100") is None              # approved, not received
    dist.post(f"/returns/{number}/receive")
    assert approve_refund(dist, number, "100") is None              # received, not inspected
    assert "after the returned packs have been received and inspected" in flashes(dist)
    assert q1(app, "SELECT COUNT(*) AS n FROM refunds")["n"] == 0


# =========================================================================================
# 11-12. Returned stock: damaged, sellable, opened, expired
# =========================================================================================
def test_11_damaged_packs_never_return_to_stock(app, client, paid):
    dist, dist_user, customer, order = paid
    before = free_dealer_packs(app, dist_user["id"])
    number = request_return(customer, app, order, 2, kind="DAMAGE", reason="Leaking")
    dist.post(f"/returns/{number}/approve")
    receive_and_inspect(dist, number, damaged=1, quarantined=1, note="One leaking, one dented")
    row = return_row(app, number)
    assert (row["status"], row["qty_damaged"], row["qty_quarantined"], row["qty_sellable"]) == (
        "INSPECTED", 1, 1, 0)
    assert free_dealer_packs(app, dist_user["id"]) == before
    moves = qall(app, "SELECT quantity_change, reason FROM distributor_stock_movements "
                      "WHERE movement_type = 'RETURN'")
    assert [m["quantity_change"] for m in moves] == [0]               # recorded, not for sale
    assert "not for sale" in moves[0]["reason"]
    # Inspecting again changes nothing.
    receive_and_inspect(dist, number, receive=False, sellable=2)
    assert free_dealer_packs(app, dist_user["id"]) == before
    # Not offered to customers either.
    html = page(dist, f"/returns/{number}")
    assert "Damaged" in html and "not for sale" in html


def test_12_sellable_packs_return_to_stock_once(app, client, paid):
    dist, dist_user, customer, order = paid
    before = free_dealer_packs(app, dist_user["id"])
    number = request_return(customer, app, order, 2)
    dist.post(f"/returns/{number}/approve")
    dist.post(f"/returns/{number}/receive")
    assert free_dealer_packs(app, dist_user["id"]) == before         # not before inspection
    receive_and_inspect(dist, number, receive=False, sellable=1, quarantined=1)  # 1 + 1 = 2
    assert free_dealer_packs(app, dist_user["id"]) == before + 1
    receive_and_inspect(dist, number, receive=False, sellable=2)
    dist.post(f"/returns/{number}/receive")
    assert free_dealer_packs(app, dist_user["id"]) == before + 1     # no duplicate addition
    assert q1(app, "SELECT COUNT(*) AS n FROM distributor_stock_movements WHERE "
                   "movement_type = 'RETURN' AND quantity_change > 0")["n"] == 1


@pytest.mark.parametrize("counts, message", [
    ({"sellable": 1}, "Classify all 2 returned pack(s)"),
    ({"sellable": 2, "opened": 1}, "Opened buckets cannot go back to sellable stock"),
    ({"sellable": -1, "damaged": 3}, "whole number of packs"),
])
def test_inspection_rules(app, client, paid, counts, message):
    dist, dist_user, customer, order = paid
    before = free_dealer_packs(app, dist_user["id"])
    number = request_return(customer, app, order, 2)
    dist.post(f"/returns/{number}/approve")
    receive_and_inspect(dist, number, **counts)
    assert message in flashes(dist)
    assert return_row(app, number)["status"] == "RECEIVED"
    assert free_dealer_packs(app, dist_user["id"]) == before


def test_expired_batch_cannot_be_sellable(app, client, paid):
    dist, dist_user, customer, order = paid
    with app.app_context():
        db.execute("UPDATE production_batches SET expiry_date = %s",
                   (date.today() - timedelta(days=1),))
    number = request_return(customer, app, order, 1)
    dist.post(f"/returns/{number}/approve")
    dist.post(f"/returns/{number}/receive")
    assert "This batch expired on" in page(dist, f"/returns/{number}")
    before = free_dealer_packs(app, dist_user["id"])
    receive_and_inspect(dist, number, receive=False, sellable=1)
    assert "cannot be sold again" in flashes(dist)
    receive_and_inspect(dist, number, receive=False, expired=1)
    assert return_row(app, number)["qty_expired"] == 1
    assert free_dealer_packs(app, dist_user["id"]) == before


# =========================================================================================
# 13. Refund receipt PDF
# =========================================================================================
def test_13_refund_receipt_pdf(app, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    refund = approve_refund(dist, number, "5000")
    pay(dist, refund, "UPI", "UPI-RCPT-42")
    for who in (dist, customer):
        pdf = who.get(f"/refunds/{refund}/receipt.pdf")
        assert pdf.status_code == 200 and pdf.mimetype == "application/pdf"
        assert pdf.data.startswith(b"%PDF")
        for text in (b"REFUND RECEIPT", refund.encode(), order["order_number"].encode(),
                     number.encode(), b"UPI-RCPT-42", b"Rs 5,000.00", b"Rs 5,400.00",
                     b"Partial refund", b"Paid"):
            assert text in pdf.data, text
    assert "Refund receipt (PDF)" in page(customer, f"/refunds/{refund}")


# =========================================================================================
# 14. Who may do what
# =========================================================================================
def test_14_unauthorized_refunds_are_refused(app, actions, client, paid):
    dist, _, customer, order = paid
    number = inspected(dist, customer, app, order, 1)
    # The customer cannot approve or pay a refund.
    assert customer.post(f"/returns/{number}/refund", data={"amount": "5400"}).status_code == 403
    refund = approve_refund(dist, number, "5400")
    assert customer.post(f"/refunds/{refund}/pay", data={
        "method": "UPI", "transaction_reference": "X", "confirm": "yes"}).status_code == 403
    # Another dealer cannot see or pay it; the manufacturer of the paint neither.
    other = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "other-dealer@example.com", client=other)
    assert other.get(f"/refunds/{refund}").status_code == 404
    assert other.post(f"/refunds/{refund}/pay", data={
        "method": "UPI", "transaction_reference": "X", "confirm": "yes"}).status_code == 404
    assert other.get(f"/refunds/{refund}/receipt.pdf").status_code == 404
    assert client.get(f"/refunds/{refund}").status_code == 404
    assert client.post(f"/returns/{number}/refund", data={"amount": "1"}).status_code == 404
    # Signed out: to the login page.
    assert app.test_client().get("/refunds").status_code == 302
    assert refund_row(app, refund)["status"] == "PENDING"


# =========================================================================================
# Dashboard, filters and dealer profit
# =========================================================================================
def test_refund_dashboard_figures_and_filters(app, client, paid):
    dist, _, customer, order = paid
    first = approve_refund(dist, inspected(dist, customer, app, order, 1), "5400")
    second = approve_refund(dist, inspected(dist, customer, app, order, 1), "3000")
    pay(dist, first, "CASH", "")
    dist.post(f"/refunds/{second}/fail", data={"failure_reason": "Bank holiday"})
    html = page(dist, "/refunds")
    for text in ("Total refunds", "Pending refunds", "Completed refunds", "Failed refunds",
                 "Total refunded amount", "₹5,400.00", first, second):
        assert text in html, text
    only_paid = page(dist, "/refunds?status=PAID")
    assert first in only_paid and second not in only_paid
    by_id = page(dist, f"/refunds?q={second}")
    assert second in by_id and first not in by_id
    assert first in page(dist, f"/refunds?q={order['order_number']}")
    party = q1(app, "SELECT buyer_id FROM orders WHERE id = %s", (order["id"],))["buyer_id"]
    assert first in page(dist, f"/refunds?party={party}")
    today = date.today().isoformat()
    assert first in page(dist, f"/refunds?from={today}&to={today}")
    assert first not in page(dist, "/refunds?to=2000-01-01")


def test_partial_refund_keeps_part_of_the_dealers_sale(app, client, paid):
    from modules import distributor_stock

    dist, dist_user, customer, order = paid
    with app.app_context():
        before = distributor_stock.profit(dist_user["id"])
    assert before["sales"] == Decimal("10800.00")
    number = inspected(dist, customer, app, order, 1)
    pay(dist, approve_refund(dist, number, "5000"), "UPI", "UPI-9")
    with app.app_context():
        after = distributor_stock.profit(dist_user["id"])
    # 10,800 sold - 5,000 refunded; the sellable pack's cost is back in stock.
    assert after["sales"] == Decimal("5800.00")
    assert after["cost"] == before["cost"] / 2

"""Dealer Payment Tracking & Receivables (manufacturer <- dealer).

On screen a "Dealer" is the internal DISTRIBUTOR role, and the orders a dealer
places with a manufacturer are DISTRIBUTOR_PURCHASE orders.

* When such an order is DELIVERED, a receivable is created automatically: one
  per order (unique keys on the order and on the invoice number), with the
  invoice number and amount of the existing invoice (INV-..., the order total).
* The dealer reports payments against it (amount, reference, payment date).
  A reported payment is SUBMITTED only: it is NOT counted as received until the
  manufacturer, or an Admin, VERIFIES it. They can also REJECT it with a reason.
* Received = the sum of VERIFIED payments. Status: PENDING (nothing received),
  PARTIALLY_PAID (some received, a balance remains) or PAID (balance 0). When
  it is fully paid the order's payment status becomes PAID too.
* No payment may exceed the outstanding balance: at submission the amount must
  fit in the balance less the payments still waiting for verification, and it
  is checked again at verification.
* An order already paid in full with the demo checkout of the Payments module
  counts as paid (a VERIFIED "CHECKOUT" payment is recorded for it). Once an
  instalment has been reported, that checkout is closed for the order, so the
  same invoice can never be paid twice. A refund approved for that checkout
  payment cancels its CHECKOUT record again.

Everything is simulated: no payment gateway, no real money.
"""
from datetime import date, datetime
from decimal import Decimal

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules import report_export
from modules.catalog_common import CatalogError, MAX_PRICE, PRICE_PLACES, fmt_money, parse_number
from modules.notifications import notify
from modules.role_management import ROLE_ADMIN, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER, role_required

receivables_bp = Blueprint("receivables", __name__)

PENDING, PARTIAL, PAID = "PENDING", "PARTIALLY_PAID", "PAID"
STATUS_LABELS = {PENDING: "Pending", PARTIAL: "Partially Paid", PAID: "Paid"}
SUBMITTED, VERIFIED, REJECTED = "SUBMITTED", "VERIFIED", "REJECTED"
PAYMENT_LABELS = {SUBMITTED: "Awaiting verification", VERIFIED: "Verified", REJECTED: "Rejected"}
DEALER_ORDER = "DISTRIBUTOR_PURCHASE"
REFERENCE_MAX, NOTE_MAX, REASON_MAX = 60, 255, 255
ZERO = Decimal("0.00")


class ReceivableError(CatalogError):
    pass


def invoice_number(order):
    return report_export.invoice_number(order)


# =========================================================================================
# Creating receivables (on delivery) and keeping them in step
# =========================================================================================
def _recalculate(receivable_id):
    """amount_received, status and last payment date from the VERIFIED payments."""
    row = query_one(
        "SELECT r.invoice_amount, r.order_id, COALESCE(SUM(p.amount), 0) AS received, "
        "MAX(p.verified_at) AS last_at FROM receivables r "
        "LEFT JOIN receivable_payments p ON p.receivable_id = r.id AND p.status = 'VERIFIED' "
        "WHERE r.id = %s GROUP BY r.id, r.invoice_amount, r.order_id", (receivable_id,))
    received = Decimal(row["received"])
    invoice = Decimal(row["invoice_amount"])
    status = PAID if received >= invoice else PARTIAL if received > 0 else PENDING
    execute("UPDATE receivables SET amount_received = %s, status = %s, last_payment_at = %s "
            "WHERE id = %s", (min(received, invoice), status, row["last_at"], receivable_id))
    return status


def _next_receipt(receivable):
    n = query_one("SELECT COUNT(*) AS n FROM receivable_payments WHERE receivable_id = %s",
                  (receivable["id"],))["n"] + 1
    return f"RCP-{receivable['invoice_number'][4:]}-{n:02d}"


def _record_checkout(receivable, user_id=None):
    """The order was paid in full at the demo checkout: record it as verified."""
    balance = Decimal(receivable["invoice_amount"]) - Decimal(receivable["amount_received"])
    if balance <= 0:
        return
    paid = query_one("SELECT transaction_id, paid_at FROM payments WHERE order_id = %s AND "
                     "status = 'PAID' ORDER BY id DESC LIMIT 1", (receivable["order_id"],))
    reference = paid["transaction_id"] if paid else "Demo checkout"
    when = paid["paid_at"] if paid and paid["paid_at"] else datetime.now()
    execute(
        "INSERT INTO receivable_payments (receipt_number, receivable_id, amount, payment_reference, "
        "payment_date, note, source, status, submitted_by, submitted_at, verified_by, verified_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 'CHECKOUT', 'VERIFIED', %s, %s, %s, %s)",
        (_next_receipt(receivable), receivable["id"], balance, reference[:REFERENCE_MAX],
         when.date(), "Paid in full with the demo checkout (Payments).", user_id, when, user_id,
         when))
    _recalculate(receivable["id"])


def create_for_order(order, user_id=None):
    """Create the receivable of a delivered dealer order (once). Call inside the
    transaction that delivers the order. Returns the receivable or None."""
    if order["order_type"] != DEALER_ORDER:
        return None
    number = invoice_number(order)
    affected, _ = execute(
        "INSERT IGNORE INTO receivables (invoice_number, order_id, manufacturer_id, dealer_id, "
        "invoice_amount, delivered_at) VALUES (%s, %s, %s, %s, %s, COALESCE(%s, NOW()))",
        (number, order["id"], order["supplier_id"], order["buyer_id"], order["total_amount"],
         order.get("delivered_at")))
    receivable = query_one("SELECT * FROM receivables WHERE order_id = %s", (order["id"],))
    if affected and receivable:
        state = query_one("SELECT payment_status FROM orders WHERE id = %s", (order["id"],))
        if state["payment_status"] in ("PAID", "REFUND_REQUESTED"):
            _record_checkout(receivable, user_id)
    return receivable


def sync_delivered(manufacturer_id=None, dealer_id=None):
    """Create the receivables of delivered dealer orders that have none yet (orders
    delivered before this feature existed). Only adds rows; never changes orders."""
    sql = ("SELECT o.* FROM orders o LEFT JOIN receivables r ON r.order_id = o.id "
           "WHERE o.order_type = %s AND o.status = 'DELIVERED' AND r.id IS NULL")
    params = [DEALER_ORDER]
    if manufacturer_id:
        sql += " AND o.supplier_id = %s"
        params.append(manufacturer_id)
    if dealer_id:
        sql += " AND o.buyer_id = %s"
        params.append(dealer_id)
    missing = query_all(sql, params)
    for order in missing:
        with transaction():
            if query_one("SELECT id FROM orders WHERE id = %s FOR UPDATE", (order["id"],)):
                create_for_order(order)
    return len(missing)


# --- Hooks used by the Payments module (demo checkout) ----------------------------------------
def checkout_blocked(order_id):
    """Why the full demo checkout is closed for this order (instalments started), or None."""
    row = query_one(
        "SELECT r.invoice_number, r.amount_received, (SELECT COUNT(*) FROM receivable_payments p "
        "WHERE p.receivable_id = r.id AND p.status = 'SUBMITTED') AS waiting "
        "FROM receivables r WHERE r.order_id = %s", (order_id,))
    if row and (row["amount_received"] > 0 or row["waiting"]):
        return (f"Invoice {row['invoice_number']} is being paid in instalments. Pay the balance "
                "under Payments → Invoices to pay.")
    return None


def checkout_paid(order_id, user_id):
    """The order was just paid at the demo checkout: settle its receivable, if any."""
    receivable = query_one("SELECT * FROM receivables WHERE order_id = %s FOR UPDATE", (order_id,))
    if receivable:
        _record_checkout(receivable, user_id)
        execute("UPDATE orders SET payment_status = 'PAID' WHERE id = %s", (order_id,))


def checkout_refunded(order_id):
    """A checkout payment was refunded: its CHECKOUT record no longer counts."""
    receivable = query_one("SELECT * FROM receivables WHERE order_id = %s FOR UPDATE", (order_id,))
    if receivable:
        execute("UPDATE receivable_payments SET status = 'REJECTED', reject_reason = %s "
                "WHERE receivable_id = %s AND source = 'CHECKOUT' AND status = 'VERIFIED'",
                ("Refunded (demo checkout payment).", receivable["id"]))
        _recalculate(receivable["id"])


# =========================================================================================
# Dealer: submit a payment
# =========================================================================================
def _lock(invoice):
    receivable = query_one("SELECT * FROM receivables WHERE invoice_number = %s FOR UPDATE",
                           (invoice,))
    if receivable is None:
        raise ReceivableError("Invoice not found.", http_status=404)
    return receivable


def _waiting(receivable_id):
    return Decimal(query_one(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM receivable_payments WHERE receivable_id = %s "
        "AND status = 'SUBMITTED'", (receivable_id,))["n"])


def validate_submission(source):
    errors, data = {}, {}
    invoice = str(source.get("invoice_number") or "").strip().upper()
    if not invoice:
        errors["invoice_number"] = "Select the invoice you are paying."
    data["invoice_number"] = invoice
    amount, problem = parse_number(source.get("amount"), "Payment amount", places=PRICE_PLACES,
                                   maximum=MAX_PRICE, positive=True)
    if problem:
        errors["amount"] = problem
    data["amount"] = amount
    reference = str(source.get("payment_reference") or "").strip()
    if not reference:
        errors["payment_reference"] = "Enter the payment reference (UTR, cheque or transfer number)."
    elif len(reference) > REFERENCE_MAX:
        errors["payment_reference"] = f"The reference must be at most {REFERENCE_MAX} characters."
    data["payment_reference"] = reference
    text = str(source.get("payment_date") or "").strip()
    try:
        paid_on = date.fromisoformat(text) if text else date.today()
    except ValueError:
        errors["payment_date"] = "Enter the payment date as YYYY-MM-DD."
        paid_on = None
    if paid_on and paid_on > date.today():
        errors["payment_date"] = "The payment date cannot be in the future."
    data["payment_date"] = paid_on
    data["note"] = (str(source.get("note") or "").strip()[:NOTE_MAX]) or None
    return data, errors


def submit_payment(dealer_id, user_id, data):
    """Record a payment the dealer made, waiting for verification. Returns its receipt number."""
    with transaction():
        receivable = _lock(data["invoice_number"])
        if receivable["dealer_id"] != dealer_id:
            raise ReceivableError("Invoice not found.", http_status=404)
        order = query_one("SELECT order_number, payment_status FROM orders WHERE id = %s FOR UPDATE",
                          (receivable["order_id"],))
        if receivable["status"] == PAID:
            raise ReceivableError(f"Invoice {receivable['invoice_number']} is already paid in full.",
                                  field="amount")
        if order["payment_status"] != "UNPAID":
            raise ReceivableError(f"Order {order['order_number']} was already paid with the "
                                  "online checkout.", field="amount")
        balance = Decimal(receivable["invoice_amount"]) - Decimal(receivable["amount_received"])
        waiting = _waiting(receivable["id"])
        room = balance - waiting
        if data["amount"] > room:
            extra = (f" ({fmt_money(waiting)} already submitted is waiting for verification)"
                     if waiting else "")
            raise ReceivableError(
                f"The payment cannot be more than the outstanding balance: you can submit at "
                f"most {fmt_money(max(room, ZERO))}{extra}.", field="amount")
        receipt = _next_receipt(receivable)
        execute(
            "INSERT INTO receivable_payments (receipt_number, receivable_id, amount, "
            "payment_reference, payment_date, note, source, status, submitted_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, 'DEALER', 'SUBMITTED', %s)",
            (receipt, receivable["id"], data["amount"], data["payment_reference"],
             data["payment_date"], data["note"], user_id))
        dealer = query_one("SELECT company_name FROM users WHERE id = %s", (dealer_id,))
        notify(receivable["manufacturer_id"], "PAYMENT_RECEIVED", "Payment submitted for verification",
               f"{dealer['company_name']} reported {fmt_money(data['amount'])} for invoice "
               f"{receivable['invoice_number']} (ref. {data['payment_reference']}). Verify it to "
               "count it as received.", f"/receivables/{receivable['invoice_number']}")
    return receipt


# =========================================================================================
# Manufacturer / Admin: verify or reject
# =========================================================================================
def _lock_payment(receipt, user):
    payment = query_one("SELECT p.receivable_id, r.manufacturer_id, r.invoice_number FROM "
                        "receivable_payments p JOIN receivables r ON r.id = p.receivable_id "
                        "WHERE p.receipt_number = %s", (receipt,))
    if payment is None or not _may_verify(payment, user):
        raise ReceivableError("Payment not found.", http_status=404)
    receivable = _lock(payment["invoice_number"])
    locked = query_one("SELECT * FROM receivable_payments WHERE receipt_number = %s FOR UPDATE",
                       (receipt,))
    if locked["status"] != SUBMITTED:
        raise ReceivableError(f"Payment {receipt} was already "
                              f"{PAYMENT_LABELS[locked['status']].lower()}.")
    return receivable, locked


def _may_verify(row, user):
    return user.role == ROLE_ADMIN or (user.role == ROLE_MANUFACTURER
                                       and row["manufacturer_id"] == user.id)


def verify_payment(receipt, user):
    """Count a submitted payment as received. Returns the invoice status after it."""
    with transaction():
        receivable, payment = _lock_payment(receipt, user)
        balance = Decimal(receivable["invoice_amount"]) - Decimal(receivable["amount_received"])
        if Decimal(payment["amount"]) > balance:
            raise ReceivableError(f"{fmt_money(payment['amount'])} is more than the outstanding "
                                  f"balance of {fmt_money(balance)}. Reject this payment instead.")
        execute("UPDATE receivable_payments SET status = 'VERIFIED', verified_by = %s, "
                "verified_at = NOW() WHERE id = %s", (user.id, payment["id"]))
        status = _recalculate(receivable["id"])
        if status == PAID:
            execute("UPDATE orders SET payment_status = 'PAID' WHERE id = %s AND "
                    "payment_status = 'UNPAID'", (receivable["order_id"],))
        left = balance - Decimal(payment["amount"])
        notify(receivable["dealer_id"], "PAYMENT_SUCCESS", "Payment verified",
               f"{fmt_money(payment['amount'])} for invoice {receivable['invoice_number']} was "
               f"verified. Balance: {fmt_money(left)} ({STATUS_LABELS[status]}).",
               f"/invoices/{receivable['invoice_number']}")
    return status


def reject_payment(receipt, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise ReceivableError("Give a reason for rejecting the payment.", field="reason")
    with transaction():
        receivable, payment = _lock_payment(receipt, user)
        execute("UPDATE receivable_payments SET status = 'REJECTED', reject_reason = %s, "
                "verified_by = %s, verified_at = NOW() WHERE id = %s",
                (reason[:REASON_MAX], user.id, payment["id"]))
        notify(receivable["dealer_id"], "PAYMENT_FAILED", "Payment not verified",
               f"{fmt_money(payment['amount'])} for invoice {receivable['invoice_number']} was "
               f"rejected: {reason[:150]}", f"/invoices/{receivable['invoice_number']}")


# =========================================================================================
# Reading
# =========================================================================================
SELECT = (
    "SELECT r.*, (r.invoice_amount - r.amount_received) AS balance, o.order_number, "
    "o.payment_status AS order_payment_status, "
    "d.company_name AS dealer_name, d.full_name AS dealer_contact, d.email AS dealer_email, "
    "d.phone AS dealer_phone, d.company_address AS dealer_address, "
    "m.company_name AS manufacturer_name, m.full_name AS manufacturer_contact, "
    "m.email AS manufacturer_email, m.phone AS manufacturer_phone, "
    "(SELECT COALESCE(SUM(p.amount), 0) FROM receivable_payments p WHERE p.receivable_id = r.id "
    " AND p.status = 'SUBMITTED') AS awaiting, "
    "(SELECT COUNT(*) FROM receivable_payments p WHERE p.receivable_id = r.id "
    " AND p.status = 'SUBMITTED') AS awaiting_count "
    "FROM receivables r JOIN orders o ON o.id = r.order_id "
    "JOIN users d ON d.id = r.dealer_id JOIN users m ON m.id = r.manufacturer_id WHERE 1 = 1"
)


def list_receivables(manufacturer_id=None, dealer_id=None, status="", q=""):
    sql, params = SELECT, []
    if manufacturer_id:
        sql += " AND r.manufacturer_id = %s"
        params.append(manufacturer_id)
    if dealer_id:
        sql += " AND r.dealer_id = %s"
        params.append(dealer_id)
    if status == "OUTSTANDING":
        sql += " AND r.status <> 'PAID'"
    elif status in STATUS_LABELS:
        sql += " AND r.status = %s"
        params.append(status)
    if q:
        like = f"%{q}%"
        sql += " AND (r.invoice_number LIKE %s OR o.order_number LIKE %s OR d.company_name LIKE %s)"
        params.extend([like, like, like])
    return query_all(sql + " ORDER BY r.delivered_at DESC, r.id DESC", params)


def get_receivable(invoice):
    return query_one(SELECT + " AND r.invoice_number = %s", (invoice,))


PAYMENT_SELECT = (
    "SELECT p.*, r.invoice_number, r.invoice_amount, r.manufacturer_id, r.dealer_id, "
    "o.order_number, d.company_name AS dealer_name, m.company_name AS manufacturer_name, "
    "us.full_name AS submitted_by_name, uv.full_name AS verified_by_name "
    "FROM receivable_payments p JOIN receivables r ON r.id = p.receivable_id "
    "JOIN orders o ON o.id = r.order_id JOIN users d ON d.id = r.dealer_id "
    "JOIN users m ON m.id = r.manufacturer_id "
    "LEFT JOIN users us ON us.id = p.submitted_by LEFT JOIN users uv ON uv.id = p.verified_by "
    "WHERE 1 = 1"
)


def payments_for(receivable_id):
    return query_all(PAYMENT_SELECT + " AND p.receivable_id = %s ORDER BY p.submitted_at, p.id",
                     (receivable_id,))


def payment_history(manufacturer_id=None, dealer_id=None, status=None):
    sql, params = PAYMENT_SELECT, []
    if manufacturer_id:
        sql += " AND r.manufacturer_id = %s"
        params.append(manufacturer_id)
    if dealer_id:
        sql += " AND r.dealer_id = %s"
        params.append(dealer_id)
    if status:
        sql += " AND p.status = %s"
        params.append(status)
    return query_all(sql + " ORDER BY p.submitted_at DESC, p.id DESC", params)


def get_payment(receipt):
    return query_one(PAYMENT_SELECT + " AND p.receipt_number = %s", (receipt,))


def balance_after(payment):
    """Outstanding balance right after this verified payment was counted."""
    paid = query_one(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM receivable_payments WHERE receivable_id = %s "
        "AND status = 'VERIFIED' AND (verified_at < %s OR (verified_at = %s AND id <= %s))",
        (payment["receivable_id"], payment["verified_at"], payment["verified_at"], payment["id"]))
    return max(Decimal(payment["invoice_amount"]) - Decimal(paid["n"]), ZERO)


def summary(rows):
    invoiced = sum((Decimal(r["invoice_amount"]) for r in rows), ZERO)
    received = sum((Decimal(r["amount_received"]) for r in rows), ZERO)
    return {
        "to_receive": invoiced,
        "received": received,
        "pending": invoiced - received,
        "pending_invoices": sum(1 for r in rows if r["status"] != PAID),
        "paid_invoices": sum(1 for r in rows if r["status"] == PAID),
        "awaiting": sum((Decimal(r["awaiting"]) for r in rows), ZERO),
        "awaiting_count": sum(int(r["awaiting_count"]) for r in rows),
    }


def dealer_outstanding(dealer_id):
    """For the dealer dashboard: invoices with a balance and their total."""
    sync_delivered(dealer_id=dealer_id)
    rows = list_receivables(dealer_id=dealer_id, status="OUTSTANDING")
    return {"rows": rows[:5], "count": len(rows),
            "total": sum((Decimal(r["balance"]) for r in rows), ZERO)}


# =========================================================================================
# PDFs
# =========================================================================================
def _transaction_rows(receivable, payments, focus=None):
    """The invoice's payment transactions in order, with the balance after each
    verified payment (submitted / rejected ones do not change the balance)."""
    rows, received = [], ZERO
    invoice = Decimal(receivable["invoice_amount"])
    for p in sorted(payments, key=lambda p: (p["verified_at"] or p["submitted_at"], p["id"])):
        balance = None
        if p["status"] == VERIFIED:
            received += Decimal(p["amount"])
            balance = max(invoice - received, ZERO)
        rows.append({
            "receipt_number": p["receipt_number"], "date": f"{p['payment_date']:%d %b %Y}",
            "reference": p["payment_reference"] or "-",
            "method": "Online checkout" if p["source"] == "CHECKOUT" else "Dealer payment",
            "status": PAYMENT_LABELS[p["status"]], "amount": p["amount"], "balance": balance,
            "focus": bool(focus and p["id"] == focus["id"]),
        })
    return rows, received


def _invoice_payments_pdf(receivable, payments, focus=None):
    """Branded PDF for one invoice: a payment receipt (``focus`` = the payment) or,
    without ``focus``, the invoice's payment statement."""
    money = lambda v: report_export.cell_text(v, "money")  # noqa: E731
    receipt = focus is not None
    number = focus["receipt_number"] if receipt else receivable["invoice_number"]
    pdf = report_export._Pdf(
        f"CoatWise - {'Payment receipt' if receipt else 'Payment statement'} {number}",
        report_export.INVOICE_SIZE)
    report_export._doc_header(pdf, "PAYMENT RECEIPT" if receipt else "PAYMENT STATEMENT", number)
    rows, received = _transaction_rows(receivable, payments, focus)
    balance = max(Decimal(receivable["invoice_amount"]) - received, ZERO)
    if receipt:
        cells = [("Receipt number", focus["receipt_number"]),
                 ("Payment date", f"{focus['payment_date']:%d %b %Y}"),
                 ("Invoice", receivable["invoice_number"]),
                 ("Order ID", receivable["order_number"]),
                 ("Status", "Verified")]
    else:
        cells = [("Invoice", receivable["invoice_number"]),
                 ("Order ID", receivable["order_number"]),
                 ("Delivered", f"{receivable['delivered_at']:%d %b %Y}"),
                 ("Transactions", len(rows)),
                 ("Status", STATUS_LABELS[receivable["status"]])]
    report_export._doc_strip(pdf, cells, highlight="Status")
    report_export._doc_parties(pdf, [
        ("RECEIVED FROM (DEALER)", receivable["dealer_name"],
         [receivable["dealer_contact"], receivable["dealer_phone"], receivable["dealer_email"],
          receivable["dealer_address"]]),
        ("RECEIVED BY (MANUFACTURER)", receivable["manufacturer_name"],
         [receivable["manufacturer_contact"], receivable["manufacturer_phone"],
          receivable["manufacturer_email"]])])
    report_export._doc_table(
        pdf, "Payment transactions for invoice " + receivable["invoice_number"], [
            ("Receipt", 92, "l", "receipt_number", "text"), ("Date", 62, "l", "date", "text"),
            ("Reference", 96, "l", "reference", "text"), ("Method", 82, "l", "method", "text"),
            ("Status", 70, "l", "status", "text"), ("Amount", 74, "r", "amount", "money"),
            ("Balance after", 80, "r", "balance", "money")],
        rows, empty="No payments yet.", highlight=lambda r: r["focus"],
        totals={"receipt_number": "Total received (verified)", "amount": received,
                "balance": balance})
    lines = [("Invoice amount", money(receivable["invoice_amount"])),
             ("Total received", money(received))]
    notes = ["Only payments verified by the manufacturer count as received; submitted "
             "payments waiting for verification and rejected ones do not."]
    if receipt:
        lines.insert(1, ("This payment", money(focus["amount"])))
        verified = f"{focus['verified_at']:%d %b %Y, %H:%M}"
        notes.insert(0, f"Payment reference {focus['payment_reference'] or '-'}, verified on "
                        f"{verified}" + (f" by {focus['verified_by_name']}."
                                          if focus["verified_by_name"] else "."))
        notes.insert(1, "Paid through: " + ("online checkout (Payments)" if focus["source"] ==
                                            "CHECKOUT" else "payment reported by the dealer and "
                                            "verified by the manufacturer") + ".")
    report_export._doc_totals(pdf, lines, "Balance due", money(balance), notes)
    report_export._doc_closing(
        pdf, "Thank you for your payment." if receipt else "CoatWise invoice payment statement",
        "SIMULATED payment tracking for demonstration: no payment gateway is connected and no "
        "real money was transferred by CoatWise. Generated from the invoice and payment records.")
    return pdf.build()


def receipt_pdf(payment):
    """The payment confirmation receipt of one verified payment."""
    receivable = get_receivable(payment["invoice_number"])
    return _invoice_payments_pdf(receivable, payments_for(receivable["id"]), focus=payment)


def statement_pdf(receivable):
    """Every payment transaction of one invoice."""
    return _invoice_payments_pdf(receivable, payments_for(receivable["id"]))


def report_pdf(rows, payments, title_scope):
    s = summary(rows)
    money = lambda v: report_export.cell_text(v, "money")  # noqa: E731
    pdf = report_export._Pdf("CoatWise - Dealer receivables report")
    pdf.write("Dealer Payments & Receivables Report", 16, True, 24)
    for line in (title_scope, f"Generated: {datetime.now():%d %b %Y, %H:%M}",
                 f"Total amount to receive: {money(s['to_receive'])}    "
                 f"Total received: {money(s['received'])}    Pending: {money(s['pending'])}",
                 f"Pending invoices: {s['pending_invoices']}    Paid invoices: {s['paid_invoices']}"
                 f"    Awaiting verification: {money(s['awaiting'])}"):
        pdf.write(line, 9.5, False, 14)
    pdf.y -= 6
    report_export._table(pdf, {
        "title": "Invoices", "empty": "No invoices.", "truncated": False, "note": None,
        "columns": [{"key": "invoice_number", "label": "Invoice", "kind": "text"},
                    {"key": "dealer_name", "label": "Dealer", "kind": "text"},
                    {"key": "order_number", "label": "Order ID", "kind": "text"},
                    {"key": "delivered", "label": "Delivered", "kind": "text"},
                    {"key": "invoice_amount", "label": "Invoice amount", "kind": "money"},
                    {"key": "amount_received", "label": "Received", "kind": "money"},
                    {"key": "balance", "label": "Balance", "kind": "money"},
                    {"key": "paid_on", "label": "Payment date", "kind": "text"},
                    {"key": "status_label", "label": "Status", "kind": "text"}],
        "rows": [{**r, "delivered": f"{r['delivered_at']:%d %b %Y}",
                  "paid_on": f"{r['last_payment_at']:%d %b %Y}" if r["last_payment_at"] else "-",
                  "status_label": STATUS_LABELS[r["status"]]} for r in rows],
        "totals": {"invoice_number": "Total", "invoice_amount": s["to_receive"],
                   "amount_received": s["received"], "balance": s["pending"]},
    })
    report_export._table(pdf, {
        "title": "Payment transactions", "empty": "No payments yet.", "truncated": False,
        "note": "Only verified payments count as received.",
        "columns": [{"key": "receipt_number", "label": "Receipt", "kind": "text"},
                    {"key": "invoice_number", "label": "Invoice", "kind": "text"},
                    {"key": "dealer_name", "label": "Dealer", "kind": "text"},
                    {"key": "paid", "label": "Payment date", "kind": "text"},
                    {"key": "payment_reference", "label": "Reference", "kind": "text"},
                    {"key": "amount", "label": "Amount", "kind": "money"},
                    {"key": "status_label", "label": "Status", "kind": "text"},
                    {"key": "verified", "label": "Verified on", "kind": "text"}],
        "rows": [{**p, "paid": f"{p['payment_date']:%d %b %Y}",
                  "status_label": PAYMENT_LABELS[p["status"]],
                  "verified": (f"{p['verified_at']:%d %b %Y}"
                               if p["verified_at"] and p["status"] == VERIFIED else "-")}
                 for p in payments],
        "totals": None,
    })
    return pdf.build()


# =========================================================================================
# Pages: manufacturer and Admin
# =========================================================================================
def _scope():
    """The manufacturer whose receivables are shown (None = every manufacturer, for Admin)."""
    return current_user.id if current_user.role == ROLE_MANUFACTURER else None


def _filters():
    status = (request.args.get("status") or "").upper()
    status = status if status in STATUS_LABELS or status == "OUTSTANDING" else ""
    q = (request.args.get("q") or "").strip()[:60]
    return status, q


@receivables_bp.route("/receivables")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def index():
    scope = _scope()
    sync_delivered(manufacturer_id=scope)
    status, q = _filters()
    every = list_receivables(manufacturer_id=scope)
    rows = list_receivables(manufacturer_id=scope, status=status, q=q)
    from modules import refunds

    return render_template(
        "receivables/index.html", rows=rows, totals=summary(every), status=status, q=q,
        refunded=refunds.refunded_to_dealers(scope),
        waiting=payment_history(manufacturer_id=scope, status=SUBMITTED),
        labels=STATUS_LABELS, payment_labels=PAYMENT_LABELS)


@receivables_bp.route("/receivables/report.pdf")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def report():
    scope = _scope()
    status, q = _filters()
    rows = list_receivables(manufacturer_id=scope, status=status, q=q)
    ids = {r["id"] for r in rows}
    payments = [p for p in payment_history(manufacturer_id=scope) if p["receivable_id"] in ids]
    who = (f"Manufacturer: {current_user.company_name or current_user.full_name}"
           if scope else "All manufacturers (Admin)")
    if status:
        who += f"    Status: {STATUS_LABELS.get(status, 'Outstanding')}"
    pdf = report_pdf(rows, payments, who)
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": 'attachment; filename="dealer-receivables-report.pdf"'})


def _detail(invoice, dealer_view):
    receivable = get_receivable(invoice.upper())
    if receivable is None:
        abort(404)
    user = current_user
    allowed = (user.role == ROLE_ADMIN
               or (user.role == ROLE_MANUFACTURER and receivable["manufacturer_id"] == user.id)
               or (user.role == ROLE_DISTRIBUTOR and receivable["dealer_id"] == user.id))
    if not allowed or dealer_view != (user.role == ROLE_DISTRIBUTOR):
        abort(404)
    from modules import refunds

    return render_template(
        "receivables/detail.html", r=receivable, payments=payments_for(receivable["id"]),
        refunds=refunds.for_order(receivable["order_id"]), refund_labels=refunds.STATUS_LABELS,
        dealer_view=dealer_view, labels=STATUS_LABELS, payment_labels=PAYMENT_LABELS,
        today=date.today().isoformat(), form={}, errors={})


@receivables_bp.route("/receivables/<invoice>")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def detail(invoice):
    return _detail(invoice, dealer_view=False)


def _back(receipt):
    payment = get_payment(receipt)
    if payment and request.form.get("back") == "list":
        return redirect(url_for("receivables.index"))
    return redirect(url_for("receivables.detail", invoice=payment["invoice_number"])
                    if payment else url_for("receivables.index"))


@receivables_bp.route("/receivables/payments/<receipt>/verify", methods=["POST"])
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def verify(receipt):
    try:
        status = verify_payment(receipt, current_user)
    except ReceivableError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(f"Payment {receipt} verified and counted as received. Invoice status: "
              f"{STATUS_LABELS[status]}.", "success")
    return _back(receipt)


@receivables_bp.route("/receivables/payments/<receipt>/reject", methods=["POST"])
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def reject(receipt):
    try:
        reject_payment(receipt, current_user, request.form.get("reason"))
    except ReceivableError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(f"Payment {receipt} was rejected; it is not counted as received.", "warning")
    return _back(receipt)


@receivables_bp.route("/receivables/payments/<receipt>/receipt.pdf")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN, ROLE_DISTRIBUTOR)
def receipt(receipt):
    payment = get_payment(receipt)
    user = current_user
    if payment is None or not (user.role == ROLE_ADMIN or user.id in (payment["manufacturer_id"],
                                                                         payment["dealer_id"])):
        abort(404)
    if payment["status"] != VERIFIED:
        flash("A receipt is available once the payment has been verified.", "warning")
        return redirect(url_for("receivables.dealer_detail" if user.role == ROLE_DISTRIBUTOR
                                else "receivables.detail", invoice=payment["invoice_number"]))
    return Response(receipt_pdf(payment), mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="receipt-{receipt}.pdf"'})


@receivables_bp.route("/receivables/<invoice>/statement.pdf")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN, ROLE_DISTRIBUTOR)
def statement(invoice):
    """The invoice's payment transactions as a PDF (its dealer, manufacturer or Admin)."""
    receivable = get_receivable(invoice.upper())
    user = current_user
    if receivable is None or not (user.role == ROLE_ADMIN or user.id in (
            receivable["manufacturer_id"], receivable["dealer_id"])):
        abort(404)
    return Response(statement_pdf(receivable), mimetype="application/pdf", headers={
        "Content-Disposition":
            f'attachment; filename="payment-statement-{receivable["invoice_number"]}.pdf"'})


# =========================================================================================
# Pages: dealer
# =========================================================================================
def _dealer_page(form=None, errors=None, status_code=200):
    me = current_user.id
    sync_delivered(dealer_id=me)
    rows = list_receivables(dealer_id=me)
    outstanding = [r for r in rows if r["status"] != PAID]
    return render_template(
        "receivables/dealer.html", rows=rows, outstanding=outstanding, totals=summary(rows),
        history=payment_history(dealer_id=me), labels=STATUS_LABELS,
        payment_labels=PAYMENT_LABELS, form=form or {
            "invoice_number": request.args.get("invoice", "")},
        errors=errors or {}, today=date.today().isoformat()), status_code


@receivables_bp.route("/invoices")
@role_required(ROLE_DISTRIBUTOR)
def dealer_invoices():
    return _dealer_page()


@receivables_bp.route("/invoices/pay", methods=["POST"])
@role_required(ROLE_DISTRIBUTOR)
def dealer_pay():
    data, errors = validate_submission(request.form)
    if not errors:
        try:
            number = submit_payment(current_user.id, current_user.id, data)
        except ReceivableError as exc:
            if exc.http_status == 404:
                errors = {"invoice_number": "Select one of your invoices."}
            else:
                errors = {exc.field or "amount": exc.message}
        else:
            flash(f"Payment {number} of {fmt_money(data['amount'])} for invoice "
                  f"{data['invoice_number']} was submitted. It counts as paid once the "
                  "manufacturer verifies it.", "success")
            return redirect(url_for("receivables.dealer_detail", invoice=data["invoice_number"]))
    flash("Payment not submitted: " + " ".join(dict.fromkeys(errors.values())), "danger")
    return _dealer_page(request.form.to_dict(), errors, 400)


@receivables_bp.route("/invoices/<invoice>")
@role_required(ROLE_DISTRIBUTOR)
def dealer_detail(invoice):
    return _detail(invoice, dealer_view=True)

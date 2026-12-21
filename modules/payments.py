"""Order payments: a SIMULATED (demo) payment flow. No payment gateway is used.

Nothing here talks to Razorpay, Stripe or any other service, needs API keys or
moves real money. No card, UPI or bank details are ever asked for or stored.
Every payment is labelled DEMO / SIMULATED.

Who pays whom (records are kept apart by `flow`):
    DEALER_TO_MANUFACTURER  a dealer (role code DISTRIBUTOR) pays a manufacturer
    CUSTOMER_TO_DEALER      a customer (role code DEALER) pays a dealer

How a payment works:
1. The payer opens the shared payment page of one of their confirmed orders.
   It shows the products, the subtotal, GST and the amount payable.
2. "Pay now" creates a payment row (status PENDING, a unique transaction ID),
   or reuses the open one, and opens the demo checkout.
3. The demo checkout offers three buttons, decided on the server:
   - Simulate successful payment: payment PAID, order payment status PAID.
   - Simulate failed payment: payment FAILED; the order stays UNPAID (shown as
     "Payment failed") and can be paid again.
   - Cancel payment: nothing changes; the attempt stays PENDING and the order UNPAID.
4. The payer may ask for a refund; the payee approves it (a simulated refund)
   or rejects it with a reason.
Payments never touch stock: inventory is reserved and deducted by the order
workflow only.
"""
import secrets
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app

from database.db import execute, query_all, query_one, transaction
from modules.activity import log_activity
from modules.notifications import notify
from modules.catalog_common import CatalogError, fmt_money
from modules.role_management import ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER

DEMO_METHOD = "DEMO"            # payments.method of every simulated payment
DEMO_LABEL = "DEMO / SIMULATED"
SIMULATIONS = ("success", "failure", "cancel")

FLOWS = {
    "DISTRIBUTOR_PURCHASE": "DEALER_TO_MANUFACTURER",
    "DEALER_PURCHASE": "CUSTOMER_TO_DEALER",
}
FLOW_LABELS = {
    "DEALER_TO_MANUFACTURER": "Dealer → Manufacturer",
    "CUSTOMER_TO_DEALER": "Customer → Dealer",
}
# An order can be paid once its supplier has confirmed it (and not after it was
# rejected or cancelled), so a payment never waits on an order that may be refused.
PAYABLE_ORDER_STATUSES = ("ACCEPTED", "STOCK_RESERVED", "PROCESSING", "READY_FOR_DISPATCH",
                          "DISPATCHED", "IN_TRANSIT", "DELIVERED")
STATUS_LABELS = {"PENDING": "Pending", "PAID": "Paid", "FAILED": "Failed"}
REFUND_LABELS = {"REQUESTED": "Refund requested", "REFUNDED": "Refunded",
                 "REJECTED": "Refund rejected"}
ORDER_PAYMENT_LABELS = {"UNPAID": "Unpaid", "PAID": "Paid",
                        "REFUND_REQUESTED": "Refund requested", "REFUNDED": "Refunded",
                        "FAILED": "Payment failed"}
REASON_MAX = 500

ACTION_PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
ACTION_PAYMENT_MADE = "PAYMENT_MADE"
ACTION_REFUND = "PAYMENT_REFUNDED"


class PaymentError(CatalogError):
    pass


# --- Settings ----------------------------------------------------------
def tax_percent():
    try:
        value = Decimal(str(current_app.config.get("PAYMENT_TAX_PERCENT", "18")))
    except ArithmeticError:
        return Decimal("0")
    return value if Decimal("0") <= value <= Decimal("100") else Decimal("0")


# --- Amounts --------------------------------------------------------------------------------
def quote(order):
    """Subtotal (the order value), GST and the amount payable."""
    subtotal = Decimal(order["total_amount"]).quantize(Decimal("0.01"))
    pct = tax_percent()
    tax = (subtotal * pct / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"subtotal": subtotal, "tax_percent": pct, "tax_amount": tax,
            "total": subtotal + tax}


def new_transaction_id():
    return f"TXN{datetime.now():%Y%m%d%H%M%S}{secrets.token_hex(4).upper()}"


def _demo_reference(prefix):
    """A reference for the simulated payment or refund (never a real gateway ID)."""
    return f"{prefix}-{datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(4).upper()}"


# --- Reading ---------------------------------------------------------------------------------
PAYMENT_SELECT = (
    "SELECT p.*, o.order_number, o.order_type, o.status AS order_status, "
    "o.payment_status AS order_payment_status, "
    "payer.company_name AS payer_company, payer.full_name AS payer_name, "
    "payer.email AS payer_email, payer.phone AS payer_phone, "
    "payee.company_name AS payee_company, payee.full_name AS payee_name, "
    "payee.email AS payee_email, payee.phone AS payee_phone "
    "FROM payments p JOIN orders o ON o.id = p.order_id "
    "JOIN users payer ON payer.id = p.payer_id JOIN users payee ON payee.id = p.payee_id"
)


def get_payment(transaction_id):
    return query_one(PAYMENT_SELECT + " WHERE p.transaction_id = %s", (transaction_id,))


def for_order(order_id):
    return query_all(PAYMENT_SELECT + " WHERE p.order_id = %s ORDER BY p.id DESC", (order_id,))


def paid_payment(order_id):
    """The successful payment of an order, if any (refunded ones included)."""
    return query_one(PAYMENT_SELECT + " WHERE p.order_id = %s AND p.status = 'PAID' "
                     "ORDER BY p.id DESC LIMIT 1", (order_id,))


def history(user_id, *, received=False, flow=None):
    """Payments a user made (or received), newest first, one flow at a time."""
    column = "p.payee_id" if received else "p.payer_id"
    sql = PAYMENT_SELECT + f" WHERE {column} = %s"
    params = [user_id]
    if flow:
        sql += " AND p.flow = %s"
        params.append(flow)
    return query_all(sql + " ORDER BY p.created_at DESC, p.id DESC", tuple(params))


def history_sections(user):
    """The payment history lists a role sees, each for one flow."""
    sections = []
    if user.role == ROLE_DISTRIBUTOR:
        sections.append(("Payments to manufacturers", "DEALER_TO_MANUFACTURER", False))
        sections.append(("Payments from customers", "CUSTOMER_TO_DEALER", True))
    elif user.role == ROLE_DEALER:
        sections.append(("Payments to dealers", "CUSTOMER_TO_DEALER", False))
    elif user.role == ROLE_MANUFACTURER:
        sections.append(("Payments from dealers", "DEALER_TO_MANUFACTURER", True))
    return [{"title": title, "flow": flow, "received": received,
             "rows": history(user.id, received=received, flow=flow)}
            for title, flow, received in sections]


def latest_attempt(order_id):
    return query_one("SELECT status FROM payments WHERE order_id = %s ORDER BY id DESC LIMIT 1",
                     (order_id,))


def order_payment_state(order):
    """The order's payment state for display: an unpaid order whose last attempt
    failed shows as FAILED ("Payment failed"); the stored value stays UNPAID."""
    if order["payment_status"] == "UNPAID":
        last = latest_attempt(order["id"])
        if last and last["status"] == "FAILED":
            return "FAILED"
    return order["payment_status"]


def can_view(payment, user):
    return user.id in (payment["payer_id"], payment["payee_id"])


def payable(order, user):
    """Why this user cannot pay this order now, or None if they can."""
    if order["buyer_id"] != user.id or order["order_type"] not in FLOWS:
        return "Only the buyer can pay for an order."
    if order["payment_status"] != "UNPAID":
        return f"This order is already {ORDER_PAYMENT_LABELS[order['payment_status']].lower()}."
    if order["status"] not in PAYABLE_ORDER_STATUSES:
        if order["status"] == "PENDING":
            return "You can pay once the supplier has confirmed the order."
        return "This order was closed, so it cannot be paid."
    from modules import receivables

    return receivables.checkout_blocked(order["id"])


# --- Paying ---------------------------------------------------------------------------------
def _lock(order_id):
    order = query_one("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
    if order is None:
        raise PaymentError("Order not found.", http_status=404)
    return order


def start_payment(order, user):
    """Create (or reuse) a pending demo payment for the order."""
    problem = payable(order, user)
    if problem:
        raise PaymentError(problem)
    amounts = quote(order)
    with transaction():
        locked = _lock(order["id"])
        problem = payable(locked, user)
        if problem:
            raise PaymentError(problem)
        existing = query_one(
            "SELECT * FROM payments WHERE order_id = %s AND payer_id = %s AND status = 'PENDING' "
            "AND amount = %s ORDER BY id DESC LIMIT 1", (locked["id"], user.id, amounts["total"]))
        if existing:
            return existing  # reopening the checkout does not create a second attempt
        transaction_id = new_transaction_id()
        execute(
            "INSERT INTO payments (transaction_id, order_id, flow, payer_id, payer_role, "
            "payee_id, subtotal, tax_percent, tax_amount, amount, method) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (transaction_id, locked["id"], FLOWS[locked["order_type"]], user.id, user.role,
             locked["supplier_id"], amounts["subtotal"], amounts["tax_percent"],
             amounts["tax_amount"], amounts["total"], DEMO_METHOD))
    return query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))


def _own_pending(transaction_id, user):
    payment = query_one("SELECT * FROM payments WHERE transaction_id = %s FOR UPDATE",
                        (transaction_id,))
    if payment is None or payment["payer_id"] != user.id:
        raise PaymentError("Payment not found.", http_status=404)
    return payment


def _mark_paid(payment, user_id):
    execute("UPDATE payments SET status = 'PAID', gateway_payment_id = %s, method = %s, "
            "paid_at = NOW(), failure_reason = NULL WHERE id = %s",
            (_demo_reference("DEMO-PAY"), DEMO_METHOD, payment["id"]))
    execute("UPDATE orders SET payment_status = 'PAID' WHERE id = %s", (payment["order_id"],))
    from modules import receivables

    receivables.checkout_paid(payment["order_id"], user_id)
    number = query_one("SELECT order_number FROM orders WHERE id = %s",
                       (payment["order_id"],))["order_number"]
    log_activity(payment["payer_id"], ACTION_PAYMENT_MADE,
                 f"{payment['transaction_id']} for {number}", actor_id=user_id)
    log_activity(payment["payee_id"], ACTION_PAYMENT_RECEIVED,
                 f"{payment['transaction_id']} for {number}", actor_id=user_id)
    link = f"/payments/{payment['transaction_id']}"
    notify(payment["payer_id"], "PAYMENT_SUCCESS", "Payment successful",
           f"{fmt_money(payment['amount'])} paid for order {number} (demo payment).", link)
    notify(payment["payee_id"], "PAYMENT_RECEIVED", "Payment received",
           f"{fmt_money(payment['amount'])} received for order {number} (demo payment).", link)


def simulate(transaction_id, user, outcome):
    """Run one demo outcome for the payer's pending payment. Returns the payment.

    success  marks the payment and the order paid (once: a second click changes nothing)
    failure  marks the payment failed; the order stays unpaid
    cancel   changes nothing; the attempt stays pending and the order unpaid
    """
    if outcome not in SIMULATIONS:
        raise PaymentError("Unknown payment action.", http_status=404)
    if outcome == "cancel":
        payment = get_payment(transaction_id)
        if payment is None or payment["payer_id"] != user.id:
            raise PaymentError("Payment not found.", http_status=404)
        return payment
    if outcome == "failure":
        fail_payment(transaction_id, user,
                     "Simulated failure (demo): the payment was declined. No money was taken.")
        return query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))
    with transaction():
        payment = _own_pending(transaction_id, user)
        if payment["status"] == "PAID":
            return payment  # already paid: a repeated click does nothing
        if payment["status"] != "PENDING":
            raise PaymentError("This payment attempt has ended. Please start a new payment.")
        order = _lock(payment["order_id"])
        problem = payable(order, user)
        if problem:
            raise PaymentError(problem)
        if Decimal(payment["amount"]) != quote(order)["total"]:
            raise PaymentError("The order amount has changed. Please start a new payment.")
        _mark_paid(payment, user.id)
    return query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))


def fail_payment(transaction_id, user, reason):
    """Record a failed attempt (only a pending one; a paid payment never changes)."""
    with transaction():
        payment = _own_pending(transaction_id, user)
        if payment["status"] == "PENDING":
            execute("UPDATE payments SET status = 'FAILED', failure_reason = %s WHERE id = %s",
                    ((reason or "The payment failed.")[:255], payment["id"]))
            notify(payment["payer_id"], "PAYMENT_FAILED", "Payment failed",
                   f"{payment['transaction_id']}: {(reason or 'The payment failed.')[:200]}",
                   f"/payments/{payment['transaction_id']}")


# --- Refunds --------------------------------------------------------------------------------
def request_refund(transaction_id, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise PaymentError("Please give a reason for the refund.")
    with transaction():
        payment = _own_pending(transaction_id, user)
        if payment["status"] != "PAID":
            raise PaymentError("Only a successful payment can be refunded.")
        if payment["refund_status"] is not None:
            raise PaymentError("A refund was already requested for this payment.")
        _lock(payment["order_id"])
        if query_one("SELECT id FROM refunds WHERE order_id = %s AND status IN "
                     "('PENDING', 'PAID')", (payment["order_id"],)):
            raise PaymentError("Part of this order is already being refunded through a "
                               "return, so the whole payment cannot be refunded here.")
        execute("UPDATE payments SET refund_status = 'REQUESTED', refund_reason = %s, "
                "refund_requested_at = NOW() WHERE id = %s", (reason[:REASON_MAX], payment["id"]))
        execute("UPDATE orders SET payment_status = 'REFUND_REQUESTED' WHERE id = %s",
                (payment["order_id"],))
        notify(payment["payee_id"], "REFUND", "Refund requested",
               f"{payment['transaction_id']}: {reason[:200]}",
               f"/payments/{payment['transaction_id']}")


def decide_refund(transaction_id, user, approve, response=""):
    response = (response or "").strip()
    if not approve and not response:
        raise PaymentError("Please give a reason for rejecting the refund.")
    payment = query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))
    if payment is None or payment["payee_id"] != user.id:
        raise PaymentError("Payment not found.", http_status=404)
    if payment["refund_status"] != "REQUESTED":
        raise PaymentError("There is no open refund request for this payment.")
    refund_id = _demo_reference("DEMO-RFD") if approve else None  # simulated refund
    with transaction():
        locked = query_one("SELECT * FROM payments WHERE id = %s FOR UPDATE", (payment["id"],))
        if locked["refund_status"] != "REQUESTED":
            raise PaymentError("There is no open refund request for this payment.")
        _lock(payment["order_id"])
        execute("UPDATE payments SET refund_status = %s, refund_response = %s, "
                "gateway_refund_id = %s, refund_decided_at = NOW() WHERE id = %s",
                ("REFUNDED" if approve else "REJECTED", response[:REASON_MAX] or None,
                 refund_id, payment["id"]))
        execute("UPDATE orders SET payment_status = %s WHERE id = %s",
                ("REFUNDED" if approve else "PAID", payment["order_id"]))
        if approve:
            from modules import receivables

            receivables.checkout_refunded(payment["order_id"])
        notify(payment["payer_id"], "REFUND",
               "Refund approved" if approve else "Refund rejected",
               f"{payment['transaction_id']}" + (f": {response[:200]}" if response else "."),
               f"/payments/{payment['transaction_id']}")
        if approve:
            log_activity(payment["payer_id"], ACTION_REFUND, payment["transaction_id"],
                         actor_id=user.id)

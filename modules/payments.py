"""Online payments for orders, through Razorpay in TEST MODE only.

Who pays whom (records are kept apart by `flow`):
    DEALER_TO_MANUFACTURER  a dealer (role code DISTRIBUTOR) pays a manufacturer
    CUSTOMER_TO_DEALER      a customer (role code DEALER) pays a dealer

How a payment works:
1. The payer opens the shared payment page of one of their confirmed orders.
   It shows the products, the subtotal, GST and the amount payable.
2. "Pay now" creates a payment row (status PENDING, a unique transaction ID)
   and a Razorpay order for exactly that amount.
3. Razorpay Checkout (UPI, cards, net banking) runs in the browser.
4. The browser posts Razorpay's answer back. It is NOT trusted: the server
   checks the HMAC-SHA256 signature with the secret key, then fetches the
   payment from Razorpay and checks its order, amount and status. Only then
   are the payment and the order marked PAID.
5. The payer may ask for a refund; the payee approves it (Razorpay refunds the
   test payment) or rejects it with a reason.

Keys come from .env (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET). Live keys are
refused, so no real money can move.
"""
import base64
import hashlib
import hmac
import json
import secrets
import urllib.error
import urllib.request
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app

from database.db import execute, query_all, query_one, transaction
from modules.activity import log_activity
from modules.notifications import notify
from modules.catalog_common import CatalogError, fmt_money
from modules.role_management import ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER

GATEWAY_URL = "https://api.razorpay.com/v1"
CHECKOUT_JS = "https://checkout.razorpay.com/v1/checkout.js"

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
                        "REFUND_REQUESTED": "Refund requested", "REFUNDED": "Refunded"}
REASON_MAX = 500

ACTION_PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
ACTION_PAYMENT_MADE = "PAYMENT_MADE"
ACTION_REFUND = "PAYMENT_REFUNDED"


class PaymentError(CatalogError):
    pass


# --- Settings and the Razorpay API ----------------------------------------------------------
def tax_percent():
    try:
        value = Decimal(str(current_app.config.get("PAYMENT_TAX_PERCENT", "18")))
    except ArithmeticError:
        return Decimal("0")
    return value if Decimal("0") <= value <= Decimal("100") else Decimal("0")


def setup_problem():
    """Why online payment cannot run now, or None when test keys are set."""
    key_id = current_app.config.get("RAZORPAY_KEY_ID", "")
    secret = current_app.config.get("RAZORPAY_KEY_SECRET", "")
    if not key_id or not secret:
        return ("Online payment is not set up yet. The administrator must add the Razorpay "
                "test keys (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET) to the .env file.")
    if not key_id.startswith("rzp_test_"):
        return ("Only Razorpay Test Mode keys (rzp_test_...) are allowed. Live keys are "
                "refused so that no real payment can be made.")
    return None


def _gateway(method, path, body=None):
    """Call the Razorpay REST API with the secret key (server side only)."""
    problem = setup_problem()
    if problem:
        raise PaymentError(problem, http_status=503)
    key = current_app.config["RAZORPAY_KEY_ID"]
    secret = current_app.config["RAZORPAY_KEY_SECRET"]
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(f"{GATEWAY_URL}{path}", data=data, method=method)
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    request.add_header("Authorization", f"Basic {token}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("error", {}).get("description")
        except ValueError:
            detail = None
        current_app.logger.warning("Razorpay %s %s failed: %s", method, path, exc.code)
        raise PaymentError(f"The payment gateway refused the request: "
                           f"{detail or exc.reason}.", http_status=502) from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        current_app.logger.warning("Razorpay %s %s unreachable: %s", method, path, exc)
        raise PaymentError("The payment gateway could not be reached. Please try again.",
                           http_status=502) from exc


def signature_ok(gateway_order_id, gateway_payment_id, signature):
    """Razorpay's checkout signature: HMAC-SHA256(order_id|payment_id, secret)."""
    secret = current_app.config.get("RAZORPAY_KEY_SECRET", "")
    if not (secret and gateway_order_id and gateway_payment_id and signature):
        return False
    expected = hmac.new(secret.encode(), f"{gateway_order_id}|{gateway_payment_id}".encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature))


def _paise(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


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
    return None


# --- Paying ---------------------------------------------------------------------------------
def _lock(order_id):
    order = query_one("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
    if order is None:
        raise PaymentError("Order not found.", http_status=404)
    return order


def start_payment(order, user):
    """Create (or reuse) a pending payment and its Razorpay order."""
    problem = payable(order, user) or setup_problem()
    if problem:
        raise PaymentError(problem)
    amounts = quote(order)
    existing = query_one(
        "SELECT * FROM payments WHERE order_id = %s AND payer_id = %s AND status = 'PENDING' "
        "AND amount = %s AND gateway_order_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        (order["id"], user.id, amounts["total"]))
    if existing:
        return existing  # the same checkout can be opened again; no second gateway order

    transaction_id = new_transaction_id()
    gateway_order = _gateway("POST", "/orders", {
        "amount": _paise(amounts["total"]), "currency": "INR", "receipt": transaction_id,
        "notes": {"order_number": order["order_number"], "flow": FLOWS[order["order_type"]]},
    })
    if not gateway_order.get("id"):
        raise PaymentError("The payment gateway did not return an order.", http_status=502)
    with transaction():
        locked = _lock(order["id"])
        problem = payable(locked, user)
        if problem:
            raise PaymentError(problem)
        execute(
            "INSERT INTO payments (transaction_id, order_id, flow, payer_id, payer_role, "
            "payee_id, subtotal, tax_percent, tax_amount, amount, gateway_order_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (transaction_id, locked["id"], FLOWS[locked["order_type"]], user.id, user.role,
             locked["supplier_id"], amounts["subtotal"], amounts["tax_percent"],
             amounts["tax_amount"], amounts["total"], gateway_order["id"]))
    return query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))


def checkout_options(payment, user):
    """What the browser needs to open Razorpay Checkout (no secret in here)."""
    return {
        "key": current_app.config["RAZORPAY_KEY_ID"],
        "amount": _paise(payment["amount"]),
        "currency": payment["currency"],
        "name": "CoatWise",
        "description": f"Order {payment['order_number']} ({payment['transaction_id']})",
        "order_id": payment["gateway_order_id"],
        "prefill": {"name": user.full_name or "", "email": user.email or "",
                    "contact": getattr(user, "phone", "") or ""},
        "notes": {"transaction_id": payment["transaction_id"]},
        # Only UPI, cards and net banking.
        "method": {"upi": True, "card": True, "netbanking": True, "wallet": False,
                   "emi": False, "paylater": False, "cardless_emi": False},
        "theme": {"color": "#1f6f54"},
    }


def _own_pending(transaction_id, user):
    payment = query_one("SELECT * FROM payments WHERE transaction_id = %s FOR UPDATE",
                        (transaction_id,))
    if payment is None or payment["payer_id"] != user.id:
        raise PaymentError("Payment not found.", http_status=404)
    return payment


def _mark_paid(payment, gateway_payment, user_id):
    execute("UPDATE payments SET status = 'PAID', gateway_payment_id = %s, method = %s, "
            "paid_at = NOW(), failure_reason = NULL WHERE id = %s",
            (gateway_payment["id"], (gateway_payment.get("method") or "")[:30] or None,
             payment["id"]))
    execute("UPDATE orders SET payment_status = 'PAID' WHERE id = %s", (payment["order_id"],))
    number = query_one("SELECT order_number FROM orders WHERE id = %s",
                       (payment["order_id"],))["order_number"]
    log_activity(payment["payer_id"], ACTION_PAYMENT_MADE,
                 f"{payment['transaction_id']} for {number}", actor_id=user_id)
    log_activity(payment["payee_id"], ACTION_PAYMENT_RECEIVED,
                 f"{payment['transaction_id']} for {number}", actor_id=user_id)
    link = f"/payments/{payment['transaction_id']}"
    notify(payment["payer_id"], "PAYMENT_SUCCESS", "Payment successful",
           f"{fmt_money(payment['amount'])} paid for order {number}.", link)
    notify(payment["payee_id"], "PAYMENT_RECEIVED", "Payment received",
           f"{fmt_money(payment['amount'])} received for order {number}.", link)


def _gateway_payment_valid(payment, gateway_payment):
    return (gateway_payment.get("order_id") == payment["gateway_order_id"]
            and int(gateway_payment.get("amount") or 0) == _paise(payment["amount"])
            and gateway_payment.get("currency", "INR") == payment["currency"])


def _settle(payment, gateway_payment):
    """Capture an authorised payment; return the captured gateway payment or None."""
    status = gateway_payment.get("status")
    if status == "authorized":
        gateway_payment = _gateway("POST", f"/payments/{gateway_payment['id']}/capture",
                                   {"amount": _paise(payment["amount"]),
                                    "currency": payment["currency"]})
        status = gateway_payment.get("status")
    return gateway_payment if status == "captured" else None


def verify_payment(transaction_id, user, gateway_order_id, gateway_payment_id, signature):
    """Check Razorpay's answer on the server; mark the payment paid only if it holds."""
    payment = query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))
    if payment is None or payment["payer_id"] != user.id:
        raise PaymentError("Payment not found.", http_status=404)
    if payment["status"] == "PAID":
        return payment
    if gateway_order_id != payment["gateway_order_id"] or not signature_ok(
            payment["gateway_order_id"], gateway_payment_id, signature):
        fail_payment(transaction_id, user, "The payment signature could not be verified.")
        raise PaymentError("The payment could not be verified, so it was not accepted.")
    gateway_payment = _gateway("GET", f"/payments/{gateway_payment_id}")
    if not _gateway_payment_valid(payment, gateway_payment):
        fail_payment(transaction_id, user, "The gateway payment does not match this order.")
        raise PaymentError("The payment does not match this order, so it was not accepted.")
    captured = _settle(payment, gateway_payment)
    if captured is None:
        return payment  # still pending at the gateway; the status page can check again
    with transaction():
        payment = _own_pending(transaction_id, user)
        if payment["status"] != "PAID":
            _lock(payment["order_id"])
            _mark_paid(payment, captured, user.id)
    return query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))


def check_status(transaction_id, user):
    """Ask Razorpay about a pending payment (for the Pending page)."""
    payment = query_one("SELECT * FROM payments WHERE transaction_id = %s", (transaction_id,))
    if payment is None or payment["payer_id"] != user.id:
        raise PaymentError("Payment not found.", http_status=404)
    if payment["status"] != "PENDING" or not payment["gateway_order_id"]:
        return payment
    items = _gateway("GET", f"/orders/{payment['gateway_order_id']}/payments").get("items", [])
    for gateway_payment in items:
        if _gateway_payment_valid(payment, gateway_payment) and \
                gateway_payment.get("status") in ("authorized", "captured"):
            captured = _settle(payment, gateway_payment)
            if captured:
                with transaction():
                    payment = _own_pending(transaction_id, user)
                    if payment["status"] == "PENDING":
                        _lock(payment["order_id"])
                        _mark_paid(payment, captured, user.id)
                break
    else:
        if items and all(p.get("status") == "failed" for p in items):
            last = items[0].get("error_description") or "The payment failed."
            fail_payment(transaction_id, user, last)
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
    refund_id = None
    if approve:
        refund = _gateway("POST", f"/payments/{payment['gateway_payment_id']}/refund",
                          {"amount": _paise(payment["amount"]),
                           "notes": {"transaction_id": payment["transaction_id"]}})
        refund_id = refund.get("id")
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
        notify(payment["payer_id"], "REFUND",
               "Refund approved" if approve else "Refund rejected",
               f"{payment['transaction_id']}" + (f": {response[:200]}" if response else "."),
               f"/payments/{payment['transaction_id']}")
        if approve:
            log_activity(payment["payer_id"], ACTION_REFUND, payment["transaction_id"],
                         actor_id=user.id)

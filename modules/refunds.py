"""Refunds for returned paint (simulated: no money moves through CoatWise).

    Customer -> Dealer          the dealer refunds the customer
    Dealer   -> Manufacturer    the manufacturer refunds the dealer

A refund belongs to one approved return request whose packs were received and
inspected (return status INSPECTED); one refund per return request.

    PENDING  the seller approved the refund amount
    PAID     the seller confirmed the simulated payment (Cash, UPI or Bank
             transfer, with its reference); the return is then COMPLETED
    FAILED   the payment did not go through; it can be paid again later

The amount uses the original purchase price of the order line (never today's
price) and may not exceed either the original amount of the returned packs or
what is left to refund on the order: the amount paid for it minus the refunds
already approved. The original payment record is never changed; every step is
kept in refund_events.
"""
from datetime import date
from decimal import Decimal

from flask import (Blueprint, Response, abort, flash, redirect, render_template, request,
                   url_for)
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import (MAX_PRICE, PRICE_PLACES, CatalogError, fmt_money,
                                    parse_number)
from modules.notifications import notify
from modules.role_management import (ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER,
                                     role_required)

refunds_bp = Blueprint("refunds", __name__)

STATUS_LABELS = {"PENDING": "Pending", "PAID": "Paid", "FAILED": "Failed"}
METHODS = {"CASH": "Cash", "UPI": "UPI", "BANK_TRANSFER": "Bank transfer"}
FLOW_LABELS = {"CUSTOMER_TO_DEALER": "Customer refund (dealer pays)",
               "DEALER_TO_MANUFACTURER": "Dealer refund (manufacturer pays)"}
REFERENCE_MAX = 100
TEXT_MAX = 500
ZERO = Decimal("0.00")
ROLES = (ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)


# --- Amounts ----------------------------------------------------------------------------------
def paid_on_order(order_id):
    """What the buyer actually paid for the order: verified invoice payments for a
    dealer's order, otherwise the successful (not refunded) checkout payment."""
    receivable = query_one("SELECT amount_received FROM receivables WHERE order_id = %s",
                           (order_id,))
    if receivable is not None:
        return Decimal(receivable["amount_received"])
    row = query_one(
        "SELECT COALESCE(SUM(amount), 0) AS n FROM payments WHERE order_id = %s AND "
        "status = 'PAID' AND (refund_status IS NULL OR refund_status <> 'REFUNDED')",
        (order_id,))
    return Decimal(row["n"])


def refunded_on_order(order_id, exclude_id=None):
    """Refunds approved or paid on the order (a FAILED one is not money paid back)."""
    sql = ("SELECT COALESCE(SUM(amount), 0) AS n FROM refunds WHERE order_id = %s "
           "AND status IN ('PENDING', 'PAID')")
    params = [order_id]
    if exclude_id is not None:
        sql += " AND id <> %s"
        params.append(exclude_id)
    return Decimal(query_one(sql, tuple(params))["n"])


def refundable(return_row, exclude_id=None):
    """The figures for refunding a return: original amount of the returned packs at
    the original unit price, paid and already refunded on the order, and the limit."""
    item = query_one("SELECT unit_price FROM order_items WHERE id = %s",
                     (return_row["order_item_id"],))
    unit_price = Decimal(item["unit_price"])
    original = (unit_price * int(return_row["quantity"])).quantize(PRICE_PLACES)
    paid = paid_on_order(return_row["order_id"])
    refunded = refunded_on_order(return_row["order_id"], exclude_id)
    remaining = max(paid - refunded, ZERO)
    return {"unit_price": unit_price, "original": original, "paid": paid,
            "refunded": refunded, "remaining": remaining, "limit": min(original, remaining)}


# --- Reading ----------------------------------------------------------------------------------
REFUND_SELECT = (
    "SELECT f.*, r.request_number, r.request_type, r.qty_sellable, r.qty_quarantined, "
    "r.qty_damaged, r.qty_expired, o.order_number, i.product_name, i.product_code, i.pack_size, "
    "pay.company_name AS payer_company, pay.full_name AS payer_name, pay.email AS payer_email, "
    "pay.phone AS payer_phone, rec.company_name AS recipient_company, "
    "rec.full_name AS recipient_name, rec.email AS recipient_email, rec.phone AS recipient_phone, "
    "ap.full_name AS approved_by_name, pr.full_name AS processed_by_name "
    "FROM refunds f JOIN return_requests r ON r.id = f.return_request_id "
    "JOIN orders o ON o.id = f.order_id JOIN order_items i ON i.id = f.order_item_id "
    "JOIN users pay ON pay.id = f.payer_id JOIN users rec ON rec.id = f.recipient_id "
    "LEFT JOIN users ap ON ap.id = f.approved_by LEFT JOIN users pr ON pr.id = f.processed_by"
)


def get_refund(number):
    return query_one(REFUND_SELECT + " WHERE f.refund_number = %s", (number,))


def for_return(request_id):
    return query_one(REFUND_SELECT + " WHERE f.return_request_id = %s", (request_id,))


def events(refund_id):
    return query_all(
        "SELECT e.*, u.full_name AS performed_by_name FROM refund_events e "
        "LEFT JOIN users u ON u.id = e.performed_by WHERE e.refund_id = %s ORDER BY e.id",
        (refund_id,))


def list_refunds(user_id, *, q="", party_id=None, status="", date_from=None, date_to=None):
    """Refunds the user pays or receives, newest first, with the filters applied."""
    sql = REFUND_SELECT + " WHERE (f.payer_id = %s OR f.recipient_id = %s)"
    params = [user_id, user_id]
    if q:
        sql += (" AND (f.refund_number LIKE %s OR o.order_number LIKE %s "
                "OR r.request_number LIKE %s)")
        like = f"%{q}%"
        params += [like, like, like]
    if party_id:
        sql += " AND (f.payer_id = %s OR f.recipient_id = %s)"
        params += [party_id, party_id]
    if status in STATUS_LABELS:
        sql += " AND f.status = %s"
        params.append(status)
    if date_from:
        sql += " AND DATE(f.created_at) >= %s"
        params.append(date_from)
    if date_to:
        sql += " AND DATE(f.created_at) <= %s"
        params.append(date_to)
    return query_all(sql + " ORDER BY f.created_at DESC, f.id DESC", tuple(params))


def counterparties(user_id):
    """The customers / dealers / manufacturers the user has refunds with."""
    return query_all(
        "SELECT DISTINCT u.id, u.company_name, u.role FROM refunds f JOIN users u "
        "ON u.id = IF(f.payer_id = %s, f.recipient_id, f.payer_id) "
        "WHERE f.payer_id = %s OR f.recipient_id = %s ORDER BY u.company_name",
        (user_id, user_id, user_id))


def summary(rows):
    paid = [r for r in rows if r["status"] == "PAID"]
    return {"total": len(rows),
            "pending": sum(1 for r in rows if r["status"] == "PENDING"),
            "paid": len(paid),
            "failed": sum(1 for r in rows if r["status"] == "FAILED"),
            "refunded": sum((Decimal(r["amount"]) for r in paid), ZERO)}


def refunded_to_dealers(manufacturer_id=None):
    """Refunds the manufacturer paid to dealers (for the receivables figures)."""
    sql = ("SELECT COALESCE(SUM(amount), 0) AS n FROM refunds WHERE status = 'PAID' "
           "AND flow = 'DEALER_TO_MANUFACTURER'")
    params = ()
    if manufacturer_id is not None:
        sql += " AND payer_id = %s"
        params = (manufacturer_id,)
    return Decimal(query_one(sql, params)["n"])


def for_order(order_id):
    return query_all(REFUND_SELECT + " WHERE f.order_id = %s ORDER BY f.id", (order_id,))


# --- Rules ------------------------------------------------------------------------------------
def _event(refund, status, user_id, note=None, method=None, reference=None):
    execute("INSERT INTO refund_events (refund_id, status, amount, method, "
            "transaction_reference, note, performed_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (refund["id"], status, refund["amount"], method, reference,
             (note or None) and note[:TEXT_MAX], user_id))


def _lock_order(order_id):
    query_one("SELECT id FROM orders WHERE id = %s FOR UPDATE", (order_id,))


def approve(return_number, user, amount_text, note=""):
    """The seller approves the refund amount of an inspected return (full or partial)."""
    note = (note or "").strip()[:TEXT_MAX]
    amount, problem = parse_number(amount_text, "Refund amount", places=PRICE_PLACES,
                                   maximum=MAX_PRICE, positive=True)
    if problem:
        raise CatalogError(problem, field="amount", http_status=400)
    with transaction():
        row = query_one("SELECT * FROM return_requests WHERE request_number = %s FOR UPDATE",
                        (return_number,))
        if row is None or row["supplier_id"] != user.id:
            raise CatalogError("Request not found.", http_status=404)
        if row["status"] != "INSPECTED":
            raise CatalogError("A refund can be approved only after the returned packs have "
                               "been received and inspected.")
        existing = query_one("SELECT refund_number FROM refunds WHERE return_request_id = %s",
                             (row["id"],))
        if existing:
            raise CatalogError(f"Refund {existing['refund_number']} already exists for this "
                               "return; a return is refunded once.")
        _lock_order(row["order_id"])
        figures = refundable(row)
        order_number = query_one("SELECT order_number FROM orders WHERE id = %s",
                                 (row["order_id"],))["order_number"]
        if figures["remaining"] <= 0:
            raise CatalogError(
                f"Nothing is left to refund on order {order_number}: "
                f"{fmt_money(figures['paid'])} paid, {fmt_money(figures['refunded'])} already "
                "refunded. Close the return without a refund instead.", field="amount")
        if amount > figures["original"]:
            raise CatalogError(
                f"The refund cannot exceed the original amount of the returned packs: "
                f"{fmt_money(figures['original'])} ({row['quantity']} x "
                f"{fmt_money(figures['unit_price'])}).", field="amount", http_status=400)
        if amount > figures["remaining"]:
            raise CatalogError(
                f"The refund cannot exceed the remaining refundable amount of order "
                f"{order_number}: {fmt_money(figures['remaining'])}.", field="amount",
                http_status=400)
        _, refund_id = execute(
            "INSERT INTO refunds (return_request_id, order_id, order_item_id, flow, payer_id, "
            "recipient_id, quantity, unit_price, original_amount, amount, note, approved_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (row["id"], row["order_id"], row["order_item_id"], row["flow"], row["supplier_id"],
             row["requester_id"], row["quantity"], figures["unit_price"], figures["original"],
             amount, note or None, user.id))
        number = f"RFD-{refund_id:05d}"
        execute("UPDATE refunds SET refund_number = %s WHERE id = %s", (number, refund_id))
        refund = {"id": refund_id, "amount": amount}
        kind = "Full" if amount == figures["original"] else "Partial"
        _event(refund, "PENDING", user.id,
               f"{kind} refund of {fmt_money(amount)} approved for {row['request_number']}."
               + (f" {note}" if note else ""))
        notify(row["requester_id"], "REFUND", "Refund approved",
               f"{number}: {fmt_money(amount)} for return {row['request_number']}.",
               f"/refunds/{number}")
    return number


def _lock_refund(number, user):
    refund = query_one("SELECT * FROM refunds WHERE refund_number = %s FOR UPDATE", (number,))
    if refund is None or refund["payer_id"] != user.id:
        raise CatalogError("Refund not found.", http_status=404)
    return refund


def pay(number, user, method, reference, confirmed):
    """The seller confirms the simulated refund payment: only then is it PAID."""
    method = (method or "").strip().upper()
    reference = (reference or "").strip()[:REFERENCE_MAX]
    if method not in METHODS:
        raise CatalogError("Choose the refund method: Cash, UPI or Bank transfer.",
                           field="method", http_status=400)
    if method != "CASH" and not reference:
        raise CatalogError(f"Enter the {METHODS[method]} transaction reference.",
                           field="transaction_reference", http_status=400)
    if not confirmed:
        raise CatalogError("Tick the box to confirm the simulated refund payment was made.",
                           field="confirm", http_status=400)
    from modules import returns

    with transaction():
        refund = _lock_refund(number, user)
        if refund["status"] == "PAID":
            raise CatalogError(f"Refund {number} is already paid; it cannot be paid twice.")
        _lock_order(refund["order_id"])
        left = paid_on_order(refund["order_id"]) - refunded_on_order(refund["order_id"],
                                                                     exclude_id=refund["id"])
        if Decimal(refund["amount"]) > left:
            raise CatalogError(f"Only {fmt_money(max(left, ZERO))} is left to refund on this "
                               "order, so this refund cannot be paid.")
        execute("UPDATE refunds SET status = 'PAID', method = %s, transaction_reference = %s, "
                "processed_by = %s, refund_date = NOW(), failure_reason = NULL WHERE id = %s",
                (method, reference or None, user.id, refund["id"]))
        _event(refund, "PAID", user.id, "Simulated refund payment confirmed.", method,
               reference or None)
        returns.complete_with_refund(refund["return_request_id"], user.id, number)
        notify(refund["recipient_id"], "REFUND", "Refund paid",
               f"{number}: {fmt_money(refund['amount'])} by {METHODS[method]}.",
               f"/refunds/{number}")


def fail(number, user, reason):
    reason = (reason or "").strip()[:255]
    if not reason:
        raise CatalogError("Enter why the refund payment failed.", field="failure_reason",
                           http_status=400)
    with transaction():
        refund = _lock_refund(number, user)
        if refund["status"] != "PENDING":
            raise CatalogError(f"Only a pending refund can fail (this one is "
                               f"{STATUS_LABELS[refund['status']].lower()}).")
        execute("UPDATE refunds SET status = 'FAILED', failure_reason = %s, processed_by = %s "
                "WHERE id = %s", (reason, user.id, refund["id"]))
        _event(refund, "FAILED", user.id, reason)
        notify(refund["recipient_id"], "REFUND", "Refund payment failed",
               f"{number}: {reason[:200]}", f"/refunds/{number}")


# --- PDF receipt ------------------------------------------------------------------------------
def receipt_pdf(refund):
    from modules import report_export as rx

    money = lambda v: rx.cell_text(v, "money")  # noqa: E731
    pdf = rx._Pdf(f"CoatWise - Refund receipt {refund['refund_number']}", rx.INVOICE_SIZE)
    rx._doc_header(pdf, "REFUND RECEIPT", refund["refund_number"])
    when = refund["refund_date"] or refund["created_at"]
    rx._doc_strip(pdf, [("Refund ID", refund["refund_number"]),
                        ("Refund date", f"{when:%d %b %Y}" if refund["refund_date"] else "-"),
                        ("Order ID", refund["order_number"]),
                        ("Return ID", refund["request_number"]),
                        ("Status", STATUS_LABELS[refund["status"]])], highlight="Status")
    rx._doc_parties(pdf, [
        ("REFUNDED TO", refund["recipient_company"],
         [refund["recipient_name"], refund["recipient_phone"], refund["recipient_email"]]),
        ("REFUNDED BY", refund["payer_company"],
         [refund["payer_name"], refund["payer_phone"], refund["payer_email"]])])
    rx._doc_table(pdf, "Returned product", [
        ("Product", 170, "l", "product_name", "text"), ("Code", 70, "l", "product_code", "text"),
        ("Pack size", 60, "l", "pack_size", "text"), ("Returned qty", 70, "r", "quantity", "int"),
        ("Unit price", 80, "r", "unit_price", "money"),
        ("Original amount", 90, "r", "original_amount", "money")], [refund])
    rx._doc_table(pdf, "Refund transaction", [
        ("Refund ID", 90, "l", "refund_number", "text"),
        ("Method", 90, "l", "method_label", "text"),
        ("Transaction reference", 130, "l", "reference", "text"),
        ("Processed by", 110, "l", "processed", "text"),
        ("Amount", 90, "r", "amount", "money")],
        [{"refund_number": refund["refund_number"],
          "method_label": METHODS.get(refund["method"], "-") if refund["method"] else "-",
          "reference": refund["transaction_reference"] or "-",
          "processed": refund["processed_by_name"] or "-", "amount": refund["amount"]}])
    kind = "Full refund" if Decimal(refund["amount"]) == Decimal(refund["original_amount"]) \
        else "Partial refund"
    notes = [f"{kind} for return {refund['request_number']} of order {refund['order_number']} "
             f"({FLOW_LABELS[refund['flow']]}).",
             "Calculated at the original purchase price of the order."]
    rx._doc_totals(pdf, [("Original amount", money(refund["original_amount"])),
                         ("Refund status", STATUS_LABELS[refund["status"]])],
                   "Refund amount", money(refund["amount"]), notes)
    rx._doc_closing(pdf, "Refund processed by CoatWise.",
                    "SIMULATED refund for demonstration only: no payment gateway is connected and "
                    "no real money was transferred. The original payment record is unchanged.")
    return pdf.build()


# --- Pages ------------------------------------------------------------------------------------
def _refund_or_404(number):
    refund = get_refund(number)
    if refund is None or current_user.id not in (refund["payer_id"], refund["recipient_id"]):
        abort(404)
    return refund


def _date(text):
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


@refunds_bp.route("/refunds")
@role_required(*ROLES)
def index():
    q = (request.args.get("q") or "").strip()[:60]
    status = request.args.get("status", "")
    status = status if status in STATUS_LABELS else ""
    parties = counterparties(current_user.id)
    try:
        party_id = int(request.args.get("party") or 0)
    except ValueError:
        party_id = 0
    party_id = party_id if party_id in {p["id"] for p in parties} else None
    date_from, date_to = _date(request.args.get("from")), _date(request.args.get("to"))
    rows = list_refunds(current_user.id, q=q, party_id=party_id, status=status,
                        date_from=date_from, date_to=date_to)
    return render_template(
        "refunds/index.html", rows=rows, totals=summary(list_refunds(current_user.id)),
        q=q, status=status, party_id=party_id, parties=parties, date_from=date_from,
        date_to=date_to, labels=STATUS_LABELS, methods=METHODS, flows=FLOW_LABELS)


@refunds_bp.route("/refunds/<number>")
@role_required(*ROLES)
def detail(number):
    refund = _refund_or_404(number)
    return render_template("refunds/detail.html", f=refund, events=events(refund["id"]),
                           labels=STATUS_LABELS, methods=METHODS, flows=FLOW_LABELS,
                           is_payer=current_user.id == refund["payer_id"], form={})


def _act(number, run, success):
    _refund_or_404(number)
    try:
        run()
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(success, "success")
    return redirect(url_for("refunds.detail", number=number))


@refunds_bp.route("/refunds/<number>/pay", methods=["POST"])
@role_required(ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def pay_view(number):
    return _act(number, lambda: pay(number, current_user, request.form.get("method"),
                                    request.form.get("transaction_reference"),
                                    request.form.get("confirm") == "yes"),
                f"Refund {number} paid. The return is completed.")


@refunds_bp.route("/refunds/<number>/fail", methods=["POST"])
@role_required(ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def fail_view(number):
    return _act(number, lambda: fail(number, current_user, request.form.get("failure_reason")),
                f"Refund {number} recorded as failed. You can pay it again later.")


@refunds_bp.route("/returns/<return_number>/refund", methods=["POST"])
@role_required(ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def approve_view(return_number):
    row = query_one("SELECT requester_id, supplier_id FROM return_requests "
                    "WHERE request_number = %s", (return_number,))
    if row is None or current_user.id not in (row["requester_id"], row["supplier_id"]):
        abort(404)
    try:
        number = approve(return_number, current_user, request.form.get("amount"),
                         request.form.get("note"))
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
        return redirect(url_for("returns.detail", number=return_number))
    flash(f"Refund {number} approved. Record the payment to complete it.", "success")
    return redirect(url_for("refunds.detail", number=number))


@refunds_bp.route("/refunds/<number>/receipt.pdf")
@role_required(*ROLES)
def receipt(number):
    refund = _refund_or_404(number)
    if refund["status"] != "PAID":
        flash("The receipt is available once the refund is paid.", "warning")
        return redirect(url_for("refunds.detail", number=number))
    return Response(receipt_pdf(refund), mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="refund-{number}.pdf"'})

"""Payment pages: one shared payment page for dealers and customers, the
Razorpay checkout, the success / failure / pending status page, payment
history, receipts and refunds. The rules live in modules/payments.py."""
from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from modules import orders, payments, report_export
from modules.role_management import (ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER,
                                     role_required)

payments_bp = Blueprint("payments", __name__)

PAYERS = (ROLE_DISTRIBUTOR, ROLE_DEALER)
PARTIES = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER)

# Razorpay Checkout runs a script and an iframe from Razorpay; only the
# checkout page allows them, every other page keeps the strict default policy.
CHECKOUT_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://cdn.jsdelivr.net https://checkout.razorpay.com; "
    "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'; "
    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
    "img-src 'self' data: https:; "
    "frame-src https://api.razorpay.com https://checkout.razorpay.com; "
    "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
)


def _own_order(number):
    order = orders.get_order(number=number)
    if order is None or order["buyer_id"] != current_user.id:
        abort(404)
    return order


def _payment_or_404(transaction_id):
    payment = payments.get_payment(transaction_id)
    if payment is None or not payments.can_view(payment, current_user):
        abort(404)
    return payment


def _to_status(transaction_id):
    return redirect(url_for("payments.status", transaction_id=transaction_id))


# --- Payment page (shared by dealers and customers) -----------------------------------------
@payments_bp.route("/payments/order/<number>")
@login_required
@role_required(*PAYERS)
def pay(number):
    order = _own_order(number)
    return render_template(
        "payments/pay.html", order=order, items=orders.order_items(order["id"]),
        amounts=payments.quote(order), problem=payments.payable(order, current_user),
        setup_problem=payments.setup_problem(), attempts=payments.for_order(order["id"]),
        flow_label=payments.FLOW_LABELS[payments.FLOWS[order["order_type"]]],
        labels=payments.STATUS_LABELS, refund_labels=payments.REFUND_LABELS)


@payments_bp.route("/payments/order/<number>/start", methods=["POST"])
@login_required
@role_required(*PAYERS)
def start(number):
    order = _own_order(number)
    try:
        payment = payments.start_payment(order, current_user)
    except payments.PaymentError as exc:
        flash(exc.message, "danger")
        return redirect(url_for("payments.pay", number=number))
    return redirect(url_for("payments.checkout", transaction_id=payment["transaction_id"]))


@payments_bp.route("/payments/<transaction_id>/checkout")
@login_required
@role_required(*PAYERS)
def checkout(transaction_id):
    payment = _payment_or_404(transaction_id)
    if payment["payer_id"] != current_user.id:
        abort(404)
    if payment["status"] != "PENDING" or payments.setup_problem():
        return _to_status(transaction_id)
    html = render_template("payments/checkout.html", payment=payment,
                           options=payments.checkout_options(payment, current_user),
                           checkout_js=payments.CHECKOUT_JS)
    response = Response(html)
    response.headers["Content-Security-Policy"] = CHECKOUT_CSP
    return response


@payments_bp.route("/payments/<transaction_id>/verify", methods=["POST"])
@login_required
@role_required(*PAYERS)
def verify(transaction_id):
    try:
        payments.verify_payment(
            transaction_id, current_user,
            request.form.get("razorpay_order_id", "").strip(),
            request.form.get("razorpay_payment_id", "").strip(),
            request.form.get("razorpay_signature", "").strip())
    except payments.PaymentError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    return _to_status(transaction_id)


@payments_bp.route("/payments/<transaction_id>/failed", methods=["POST"])
@login_required
@role_required(*PAYERS)
def failed(transaction_id):
    try:
        payments.fail_payment(transaction_id, current_user,
                              request.form.get("reason", "").strip()[:255]
                              or "The payment was not completed.")
    except payments.PaymentError:
        abort(404)
    return _to_status(transaction_id)


@payments_bp.route("/payments/<transaction_id>/check", methods=["POST"])
@login_required
@role_required(*PAYERS)
def check(transaction_id):
    try:
        payments.check_status(transaction_id, current_user)
    except payments.PaymentError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    return _to_status(transaction_id)


# --- Status, history, receipt ----------------------------------------------------------------
@payments_bp.route("/payments/<transaction_id>")
@login_required
@role_required(*PARTIES)
def status(transaction_id):
    payment = _payment_or_404(transaction_id)
    return render_template("payments/status.html", payment=payment,
                           is_payer=payment["payer_id"] == current_user.id,
                           flow_label=payments.FLOW_LABELS[payment["flow"]],
                           labels=payments.STATUS_LABELS, refund_labels=payments.REFUND_LABELS)


@payments_bp.route("/payments")
@login_required
@role_required(*PARTIES)
def history():
    return render_template("payments/history.html",
                           sections=payments.history_sections(current_user),
                           labels=payments.STATUS_LABELS, refund_labels=payments.REFUND_LABELS)


@payments_bp.route("/payments/<transaction_id>/receipt.pdf")
@login_required
@role_required(*PARTIES)
def receipt(transaction_id):
    payment = _payment_or_404(transaction_id)
    if payment["status"] != "PAID":
        flash("A receipt is available only for a successful payment.", "warning")
        return _to_status(transaction_id)
    pdf = report_export.payment_receipt_pdf(payment, orders.order_items(payment["order_id"]))
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="receipt-{transaction_id}.pdf"'})


# --- Refunds --------------------------------------------------------------------------------
@payments_bp.route("/payments/<transaction_id>/refund", methods=["POST"])
@login_required
@role_required(*PAYERS)
def refund_request(transaction_id):
    _payment_or_404(transaction_id)
    try:
        payments.request_refund(transaction_id, current_user, request.form.get("reason", ""))
    except payments.PaymentError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash("Your refund request was sent. You will see its status here.", "success")
    return _to_status(transaction_id)


@payments_bp.route("/payments/<transaction_id>/refund/<decision>", methods=["POST"])
@login_required
@role_required(ROLE_MANUFACTURER, ROLE_DISTRIBUTOR)
def refund_decide(transaction_id, decision):
    if decision not in ("approve", "reject"):
        abort(404)
    _payment_or_404(transaction_id)
    try:
        payments.decide_refund(transaction_id, current_user, decision == "approve",
                               request.form.get("response", ""))
    except payments.PaymentError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash("Refund approved: the test payment was refunded through Razorpay."
              if decision == "approve" else "Refund request rejected.", "success")
    return _to_status(transaction_id)

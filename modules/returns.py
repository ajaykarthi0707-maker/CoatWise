"""Return and damage requests.

A buyer asks the seller to take back packs of a delivered order:
    customer (role code DEALER)      -> dealer (DISTRIBUTOR)     CUSTOMER_TO_DEALER
    dealer (role code DISTRIBUTOR)   -> manufacturer             DEALER_TO_MANUFACTURER

Statuses: PENDING -> APPROVED or REJECTED; APPROVED -> COMPLETED once the seller
has received the packs back and checked them. Stock changes only then:
    customer RETURN  : the packs go back into the dealer's free stock
    customer DAMAGE  : no stock change (the damaged packs are written off)
    dealer RETURN    : the packs leave the dealer's stock and go back into the
                       manufacturer's free stock (the same production lot)
    dealer DAMAGE    : the packs leave the dealer's stock (written off)
Every step is kept in return_request_events.
"""
import os
import uuid

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules import distributor_stock, inventory
from modules.notifications import notify
from modules.catalog_common import CatalogError
from modules.role_management import (ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER,
                                     role_required)

returns_bp = Blueprint("returns", __name__)

FLOWS = {"DISTRIBUTOR_PURCHASE": "DEALER_TO_MANUFACTURER", "DEALER_PURCHASE": "CUSTOMER_TO_DEALER"}
FLOW_LABELS = {"DEALER_TO_MANUFACTURER": "Dealer → Manufacturer",
               "CUSTOMER_TO_DEALER": "Customer → Dealer"}
TYPES = {"RETURN": "Return", "DAMAGE": "Damaged product"}
STATUS_LABELS = {"PENDING": "Pending", "APPROVED": "Approved", "REJECTED": "Rejected",
                 "COMPLETED": "Completed"}
REQUESTERS = (ROLE_DEALER, ROLE_DISTRIBUTOR)
SELLERS = (ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
TEXT_MAX = 500
# Optional photo: JPEG, PNG or WebP, checked by its first bytes, kept outside /static.
IMAGE_TYPES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png"}
IMAGE_MAX_BYTES = 900 * 1024


def upload_dir():
    path = os.path.join(current_app.root_path, "uploads", "returns")
    os.makedirs(path, exist_ok=True)
    return path


# --- Reading ---------------------------------------------------------------------------------
REQUEST_SELECT = (
    "SELECT r.*, o.order_number, o.order_type, i.product_name, i.product_code, i.pack_size, "
    "i.quantity AS ordered_quantity, req.company_name AS requester_name, "
    "sup.company_name AS supplier_name "
    "FROM return_requests r JOIN orders o ON o.id = r.order_id "
    "JOIN order_items i ON i.id = r.order_item_id "
    "JOIN users req ON req.id = r.requester_id JOIN users sup ON sup.id = r.supplier_id"
)


def get_request(number):
    return query_one(REQUEST_SELECT + " WHERE r.request_number = %s", (number,))


def events(request_id):
    return query_all(
        "SELECT e.*, u.full_name AS performed_by_name FROM return_request_events e "
        "LEFT JOIN users u ON u.id = e.performed_by WHERE e.request_id = %s ORDER BY e.id",
        (request_id,))


def list_requests(*, requester_id=None, supplier_id=None, status=""):
    sql, params = REQUEST_SELECT + " WHERE ", []
    if requester_id is not None:
        sql += "r.requester_id = %s"
        params.append(requester_id)
    else:
        sql += "r.supplier_id = %s"
        params.append(supplier_id)
    if status in STATUS_LABELS:
        sql += " AND r.status = %s"
        params.append(status)
    return query_all(sql + " ORDER BY r.created_at DESC, r.id DESC", tuple(params))


def returnable_items(buyer_id):
    """Lines of the buyer's delivered orders with packs that can still be claimed."""
    rows = query_all(
        "SELECT i.id AS item_id, i.product_name, i.product_code, i.pack_size, i.quantity, "
        "o.order_number, o.delivered_at, s.company_name AS supplier_name, "
        "(SELECT COALESCE(SUM(r.quantity), 0) FROM return_requests r "
        " WHERE r.order_item_id = i.id AND r.status <> 'REJECTED') AS claimed "
        "FROM order_items i JOIN orders o ON o.id = i.order_id "
        "JOIN users s ON s.id = o.supplier_id "
        "WHERE o.buyer_id = %s AND o.status = 'DELIVERED' ORDER BY o.delivered_at DESC, i.id",
        (buyer_id,))
    for row in rows:
        row["open"] = int(row["quantity"]) - int(row["claimed"])
    return [r for r in rows if r["open"] > 0]


# --- Rules ---------------------------------------------------------------------------------
def _event(request_id, status, user_id, note=None):
    execute("INSERT INTO return_request_events (request_id, status, note, performed_by) "
            "VALUES (%s, %s, %s, %s)", (request_id, status, (note or None) and note[:TEXT_MAX],
                                        user_id))
    row = query_one("SELECT request_number, request_type, requester_id, supplier_id "
                    "FROM return_requests WHERE id = %s", (request_id,))
    if row is None or not row["request_number"]:
        return
    what = "Damage report" if row["request_type"] == "DAMAGE" else "Return request"
    link = f"/returns/{row['request_number']}"
    if status == "PENDING":
        notify(row["supplier_id"], "RETURN_REQUEST", f"{what} received",
               f"{row['request_number']}: {(note or '')[:200]}", link)
    else:
        notify(row["requester_id"], "RETURN_UPDATE", f"{what} {status.lower()}",
               f"{row['request_number']}" + (f": {note[:200]}" if note else "."), link)


def _image(file):
    """Validate and store an optional photo; returns the stored file name or None."""
    if file is None or not file.filename:
        return None
    data = file.read(IMAGE_MAX_BYTES + 1)
    if len(data) > IMAGE_MAX_BYTES:
        raise CatalogError("The photo is too large (900 KB at most).", field="image")
    extension = next((ext for magic, ext in IMAGE_TYPES.items() if data.startswith(magic)), None)
    if extension is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        extension = ".webp"
    if extension is None:
        raise CatalogError("The photo must be a JPEG, PNG or WebP image.", field="image")
    name = uuid.uuid4().hex + extension
    with open(os.path.join(upload_dir(), name), "wb") as fh:
        fh.write(data)
    return name


def create_request(user, form, file=None):
    errors = {}
    try:
        item_id = int(form.get("item_id") or 0)
    except ValueError:
        item_id = 0
    request_type = (form.get("request_type") or "").strip()
    reason = (form.get("reason") or "").strip()
    try:
        quantity = int(form.get("quantity") or 0)
    except ValueError:
        quantity = 0
    if request_type not in TYPES:
        errors["request_type"] = "Choose return or damaged product."
    if not reason:
        errors["reason"] = "Enter the reason."
    elif len(reason) > TEXT_MAX:
        errors["reason"] = f"Keep the reason within {TEXT_MAX} characters."
    if quantity <= 0:
        errors["quantity"] = "Enter how many packs (a whole number above zero)."
    if errors:
        raise CatalogError(next(iter(errors.values())), field=errors)
    with transaction():
        item = query_one(
            "SELECT i.*, o.buyer_id, o.supplier_id, o.status AS order_status, o.order_type "
            "FROM order_items i JOIN orders o ON o.id = i.order_id WHERE i.id = %s "
            "FOR UPDATE", (item_id,))
        if item is None or item["buyer_id"] != user.id:
            raise CatalogError("Choose a product from one of your delivered orders.",
                               field={"item_id": "Choose a product from a delivered order."})
        if item["order_status"] != "DELIVERED":
            raise CatalogError("Returns can be requested only for delivered orders.",
                               field={"item_id": "This order is not delivered."})
        claimed = query_one(
            "SELECT COALESCE(SUM(quantity), 0) AS n FROM return_requests "
            "WHERE order_item_id = %s AND status <> 'REJECTED'", (item_id,))["n"]
        open_packs = int(item["quantity"]) - int(claimed)
        if quantity > open_packs:
            raise CatalogError(
                f"Only {open_packs} pack(s) of this line can still be returned.",
                field={"quantity": f"At most {open_packs} pack(s)."})
        image = _image(file)
        _, request_id = execute(
            "INSERT INTO return_requests (order_id, order_item_id, flow, requester_id, "
            "supplier_id, request_type, quantity, reason, image_path) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (item["order_id"], item_id, FLOWS[item["order_type"]], user.id, item["supplier_id"],
             request_type, quantity, reason, image))
        number = f"RET-{request_id:05d}"
        execute("UPDATE return_requests SET request_number = %s WHERE id = %s",
                (number, request_id))
        _event(request_id, "PENDING", user.id, f"{TYPES[request_type]} of {quantity} pack(s) "
                                               f"requested: {reason}")
    return number


def _lock_request(number, supplier_id):
    row = query_one("SELECT * FROM return_requests WHERE request_number = %s FOR UPDATE",
                    (number,))
    if row is None or row["supplier_id"] != supplier_id:
        raise CatalogError("Request not found.", http_status=404)
    return row


def decide(number, user, approve, response=""):
    response = (response or "").strip()[:TEXT_MAX]
    if not approve and not response:
        raise CatalogError("Enter the reason for rejecting the request.")
    with transaction():
        row = _lock_request(number, user.id)
        if row["status"] != "PENDING":
            raise CatalogError(f"This request is already {STATUS_LABELS[row['status']].lower()}.")
        status = "APPROVED" if approve else "REJECTED"
        execute("UPDATE return_requests SET status = %s, response = %s, decided_at = NOW() "
                "WHERE id = %s", (status, response or None, row["id"]))
        _event(row["id"], status, user.id, response or
               "Approved: send the packs back to the seller.")


def _restock(row, user_id):
    """Move the returned packs, following the stock rows the order used."""
    reason = f"{row['request_number']}: {TYPES[row['request_type']].lower()} of order line"
    allocations = query_all(
        "SELECT * FROM order_allocations WHERE order_item_id = %s AND status = 'DISPATCHED' "
        "ORDER BY id", (row["order_item_id"],))
    left = int(row["quantity"])
    if row["flow"] == "CUSTOMER_TO_DEALER":
        if row["request_type"] == "DAMAGE":
            return  # damaged packs are written off; the dealer's stock does not change
        for a in allocations:
            if left <= 0:
                break
            stock = query_one("SELECT * FROM distributor_stock WHERE id = %s FOR UPDATE",
                              (a["distributor_stock_id"],))
            packs = min(left, int(a["quantity"]), int(stock["quantity_dispatched"]))
            if packs > 0:
                distributor_stock._move(row["supplier_id"], user_id, stock["id"], packs,
                                        distributor_stock.RETURN, "quantity_dispatched",
                                        "quantity_available", None, reason)
                left -= packs
        return
    # Dealer -> manufacturer: the packs leave the dealer's stock first.
    for a in allocations:
        if left <= 0:
            break
        stock = query_one(
            "SELECT * FROM distributor_stock WHERE distributor_id = %s AND finished_good_id = %s "
            "FOR UPDATE", (row["requester_id"], a["finished_good_id"]))
        packs = min(left, int(a["quantity"]))
        if stock is None or int(stock["quantity_available"]) < packs:
            raise CatalogError("The dealer no longer has these packs in free stock, so the "
                               "return cannot be completed.")
        execute("UPDATE distributor_stock SET quantity_available = quantity_available - %s, "
                "quantity_received = quantity_received - %s WHERE id = %s",
                (packs, packs, stock["id"]))
        distributor_stock._record(row["requester_id"], user_id, stock["id"],
                                  distributor_stock.RETURN, -packs,
                                  int(stock["quantity_available"]) - packs, None, reason)
        if row["request_type"] == "RETURN":
            inventory._move_packs(row["supplier_id"], user_id, a["finished_good_id"], packs,
                                  "RETURN", "quantity_dispatched", "quantity_available", reason)
        left -= packs


def complete(number, user, note=""):
    """The seller received the packs back and checked them: update the stock."""
    with transaction():
        row = _lock_request(number, user.id)
        if row["status"] != "APPROVED":
            raise CatalogError("Only an approved request can be completed.")
        _restock(row, user.id)
        execute("UPDATE return_requests SET status = 'COMPLETED', completed_at = NOW() "
                "WHERE id = %s", (row["id"],))
        stock_note = ("Packs received and checked; written off as damaged."
                      if row["request_type"] == "DAMAGE" else
                      "Packs received and checked; returned to free stock.")
        _event(row["id"], "COMPLETED", user.id, ((note or "").strip() + " " + stock_note).strip())


# --- Pages ---------------------------------------------------------------------------------
def _request_or_404(number):
    row = get_request(number)
    if row is None or current_user.id not in (row["requester_id"], row["supplier_id"]):
        abort(404)
    return row


@returns_bp.route("/returns")
@role_required(ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def index():
    status = request.args.get("status", "")
    status = status if status in STATUS_LABELS else ""
    sections = []
    if current_user.role in SELLERS:
        sections.append({"title": "Requests from customers" if current_user.role ==
                         ROLE_DISTRIBUTOR else "Requests from dealers", "incoming": True,
                         "rows": list_requests(supplier_id=current_user.id, status=status)})
    if current_user.role in REQUESTERS:
        sections.append({"title": "My requests to manufacturers" if current_user.role ==
                         ROLE_DISTRIBUTOR else "My requests", "incoming": False,
                         "rows": list_requests(requester_id=current_user.id, status=status)})
    return render_template("returns/index.html", sections=sections, status=status,
                           labels=STATUS_LABELS, types=TYPES,
                           can_request=current_user.role in REQUESTERS)


@returns_bp.route("/returns/new", methods=["GET", "POST"])
@role_required(*REQUESTERS)
def new():
    items = returnable_items(current_user.id)
    form, errors = request.form.to_dict() if request.method == "POST" else {}, {}
    if request.method == "GET" and request.args.get("item"):
        form["item_id"] = request.args["item"]
    if request.method == "POST":
        try:
            number = create_request(current_user, request.form, request.files.get("image"))
        except CatalogError as exc:
            errors = exc.field if isinstance(exc.field, dict) else {"form": exc.message}
            flash(exc.message, "danger")
        else:
            flash(f"Request {number} was sent to the seller.", "success")
            return redirect(url_for("returns.detail", number=number))
    return render_template("returns/new.html", items=items, form=form, errors=errors,
                           types=TYPES), 400 if errors else 200


@returns_bp.route("/returns/<number>")
@role_required(ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def detail(number):
    row = _request_or_404(number)
    return render_template("returns/detail.html", r=row, events=events(row["id"]),
                           labels=STATUS_LABELS, types=TYPES,
                           flow_label=FLOW_LABELS[row["flow"]],
                           is_seller=current_user.id == row["supplier_id"])


@returns_bp.route("/returns/<number>/image")
@role_required(ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def image(number):
    row = _request_or_404(number)
    if not row["image_path"]:
        abort(404)
    path = os.path.join(upload_dir(), os.path.basename(row["image_path"]))
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, max_age=0)


def _seller_action(number, run, success):
    _request_or_404(number)
    try:
        run()
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(success, "success")
    return redirect(url_for("returns.detail", number=number))


@returns_bp.route("/returns/<number>/<decision>", methods=["POST"])
@role_required(*SELLERS)
def act(number, decision):
    note = request.form.get("response", "")
    if decision == "approve":
        return _seller_action(number, lambda: decide(number, current_user, True, note),
                              f"Request {number} approved.")
    if decision == "reject":
        return _seller_action(number, lambda: decide(number, current_user, False, note),
                              f"Request {number} rejected.")
    if decision == "complete":
        return _seller_action(number, lambda: complete(number, current_user, note),
                              f"Request {number} completed and the stock updated.")
    abort(404)

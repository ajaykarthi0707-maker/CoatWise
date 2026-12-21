"""Return and damage requests.

A buyer asks the seller to take back packs of a delivered order:
    customer (role code DEALER)      -> dealer (DISTRIBUTOR)     CUSTOMER_TO_DEALER
    dealer (role code DISTRIBUTOR)   -> manufacturer             DEALER_TO_MANUFACTURER

Statuses:
    PENDING -> APPROVED or REJECTED
    PENDING or APPROVED -> CANCELLED   the buyer withdraws the request before the
                           seller has received the packs
    APPROVED -> RECEIVED   the seller has the packs back

Dealer -> manufacturer: the packs are held out of the dealer's free stock as soon
as the request is sent (so they cannot be sold to a customer or asked for again);
a rejection or cancellation puts exactly those packs back, and the receipt ends
the hold - the packs have left the dealer for good, nothing is deducted twice.
    RECEIVED -> INSPECTED  each pack is classified SELLABLE, QUARANTINED, DAMAGED
                           or EXPIRED. Only SELLABLE packs go back into the
                           seller's free stock (the same production lot); opened
                           buckets and packs of an expired batch cannot be
                           SELLABLE. The other packs are recorded but never sold.
    INSPECTED -> COMPLETED when the refund is paid (modules/refunds.py), or when the
                           seller closes it without a refund (nothing was paid).
Older requests went straight from APPROVED to COMPLETED (no classification).
Every step is kept in return_request_events; every stock change is a movement.
"""
import os
import uuid

from datetime import date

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
STATUS_LABELS = {"PENDING": "Pending", "APPROVED": "Approved", "RECEIVED": "Received",
                 "INSPECTED": "Inspected", "REJECTED": "Rejected", "COMPLETED": "Completed",
                 "CANCELLED": "Cancelled"}
CLOSED_UNUSED = ("REJECTED", "CANCELLED")  # requests that never took any packs back
OPEN = ("PENDING", "APPROVED")  # not received yet: the buyer still has the packs
# Inspection result of each returned pack.
CONDITIONS = {"SELLABLE": "Sellable", "QUARANTINED": "Quarantined", "DAMAGED": "Damaged",
              "EXPIRED": "Expired"}
CONDITION_COLUMNS = {"SELLABLE": "qty_sellable", "QUARANTINED": "qty_quarantined",
                     "DAMAGED": "qty_damaged", "EXPIRED": "qty_expired"}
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
    "SELECT r.*, COALESCE(r.group_number, r.request_number) AS group_ref, "
    "o.order_number, o.order_type, i.product_id, i.product_name, i.product_code, i.pack_size, "
    "i.quantity AS ordered_quantity, i.unit_price, req.company_name AS requester_name, "
    "sup.company_name AS supplier_name, ins.full_name AS inspected_by_name "
    "FROM return_requests r JOIN orders o ON o.id = r.order_id "
    "JOIN order_items i ON i.id = r.order_item_id "
    "JOIN users req ON req.id = r.requester_id JOIN users sup ON sup.id = r.supplier_id "
    "LEFT JOIN users ins ON ins.id = r.inspected_by"
)


def get_request(number):
    return query_one(REQUEST_SELECT + " WHERE r.request_number = %s", (number,))


def get_group(number):
    """All the product lines of the request that ``number`` (the request or one of
    its lines) belongs to, in the order they were requested."""
    row = get_request(number)
    if row is None:
        return []
    return query_all(REQUEST_SELECT + " WHERE COALESCE(r.group_number, r.request_number) = %s "
                     "ORDER BY r.id", (row["group_ref"],))


def events(request_id):
    return query_all(
        "SELECT e.*, u.full_name AS performed_by_name FROM return_request_events e "
        "LEFT JOIN users u ON u.id = e.performed_by WHERE e.request_id = %s ORDER BY e.id",
        (request_id,))


def group_events(lines):
    """The history of every line of a request, oldest first."""
    if not lines:
        return []
    names = {r["id"]: f"{r['product_name']} {r['pack_size']}" for r in lines}
    marks = ", ".join(["%s"] * len(lines))
    rows = query_all(
        "SELECT e.*, u.full_name AS performed_by_name FROM return_request_events e "
        f"LEFT JOIN users u ON u.id = e.performed_by WHERE e.request_id IN ({marks}) "
        "ORDER BY e.created_at, e.id", tuple(names))
    for row in rows:
        row["product"] = names[row["request_id"]] if len(lines) > 1 else None
    return rows


_PROGRESS = ["PENDING", "APPROVED", "RECEIVED", "INSPECTED", "COMPLETED"]


def overall_status(lines):
    """One status for a request with several lines: the least advanced open line
    (rejected or cancelled lines are left aside unless every line was)."""
    live = [r["status"] for r in lines if r["status"] not in CLOSED_UNUSED]
    if not live:
        return "CANCELLED" if all(r["status"] == "CANCELLED" for r in lines) else "REJECTED"
    return min(live, key=_PROGRESS.index)


def group_rows(rows):
    """Lines -> one entry per request (newest first, as the lines came)."""
    groups = {}
    for r in rows:
        g = groups.setdefault(r["group_ref"], {"number": r["group_ref"], "lines": [],
                                               "created_at": r["created_at"],
                                               "requester_name": r["requester_name"],
                                               "supplier_name": r["supplier_name"]})
        g["lines"].append(r)
    for g in groups.values():
        g["lines"].sort(key=lambda r: r["id"])
        g["status"] = overall_status(g["lines"])
        g["packs"] = sum(int(r["quantity"]) for r in g["lines"])
        g["orders"] = sorted({r["order_number"] for r in g["lines"]})
        g["types"] = sorted({r["request_type"] for r in g["lines"]})
    return list(groups.values())


def list_requests(*, requester_id=None, supplier_id=None, status=""):
    sql, params = REQUEST_SELECT + " WHERE ", []
    if requester_id is not None:
        sql += "r.requester_id = %s"
        params.append(requester_id)
    else:
        sql += "r.supplier_id = %s"
        params.append(supplier_id)
    return query_all(sql + " ORDER BY r.created_at DESC, r.id DESC", tuple(params))


def returnable_items(buyer_id):
    """Lines of the buyer's delivered orders with packs that can still be claimed."""
    rows = query_all(
        "SELECT i.id AS item_id, i.product_id, i.product_name, i.product_code, i.pack_size, "
        "i.quantity, o.order_type, "
        "o.order_number, o.delivered_at, o.supplier_id, s.company_name AS supplier_name, "
        "(SELECT COALESCE(SUM(r.quantity), 0) FROM return_requests r "
        " WHERE r.order_item_id = i.id AND r.status NOT IN ('REJECTED', 'CANCELLED')) AS claimed "
        "FROM order_items i JOIN orders o ON o.id = i.order_id "
        "JOIN users s ON s.id = o.supplier_id "
        "WHERE o.buyer_id = %s AND o.status = 'DELIVERED' ORDER BY o.delivered_at DESC, i.id",
        (buyer_id,))
    out, products = [], {}
    for row in rows:
        row["open"] = int(row["quantity"]) - int(row["claimed"])
        row["stock"] = None
        row["members"] = [row["item_id"]]
        if row["order_type"] != "DISTRIBUTOR_PURCHASE":
            out.append(row)  # customers: one row per order line, as before
            continue
        # Dealers: one row per product and pack size, whatever the number of orders it
        # was bought on - the stock figures are per product and pack size, so the
        # packs that can be returned are too (the request is split over the orders
        # when it is sent).
        key = (row["supplier_id"], row["product_id"], row["pack_size"])
        group = products.get(key)
        if group is None:
            group = products[key] = dict(row, orders=[], quantity=0, claimed=0, open=0,
                                         members=[])
            out.append(group)
        group["members"].append(row["item_id"])
        group["orders"].append(row["order_number"])
        group["quantity"] += int(row["quantity"])
        group["claimed"] += int(row["claimed"])
        group["open"] += row["open"]
    for group in products.values():
        group["item_id"] = min(group["members"])  # the oldest line stands for the product
        group["orders"].sort()
        group["order_number"] = ", ".join(group["orders"])
        group["stock"] = dealer_return_stock(buyer_id, group["product_id"], group["pack_size"])
        group["flagged"] = group["open"] > 0 and group["stock"]["inconsistent"]
        group["open"] = min(group["open"], group["stock"]["can_return"])
    # A product whose records do not add up stays listed (0, flagged) for investigation.
    return [r for r in out if r["open"] > 0 or r.get("flagged")]


def _dealer_lines(dealer_id, supplier_id, product_id, pack_size):
    """A dealer's delivered order lines of one product and pack size, oldest first,
    locked, each with the packs it still has open for a return."""
    lines = query_all(
        "SELECT i.*, o.buyer_id, o.supplier_id, o.status AS order_status, o.order_type, "
        "o.order_number, o.delivered_at FROM order_items i JOIN orders o ON o.id = i.order_id "
        "WHERE o.buyer_id = %s AND o.supplier_id = %s AND o.order_type = 'DISTRIBUTOR_PURCHASE' "
        "AND o.status = 'DELIVERED' AND i.product_id = %s AND i.pack_size = %s "
        "ORDER BY o.delivered_at, i.id FOR UPDATE",
        (dealer_id, supplier_id, product_id, pack_size))
    for line in lines:
        line["claimed"] = int(query_one(
            "SELECT COALESCE(SUM(quantity), 0) AS n FROM return_requests "
            "WHERE order_item_id = %s AND status NOT IN ('REJECTED', 'CANCELLED')",
            (line["id"],))["n"])
        line["open"] = int(line["quantity"]) - line["claimed"]
    return lines


def dealer_return_stock(dealer_id, product_id, pack_size, lock=False):
    """A dealer's figures for one product and pack size, for returns to the manufacturer:

        can return = purchased - previously returned - sold - pending returns

    * purchased: packs of delivered orders from manufacturers;
    * previously returned: packs of returns the manufacturer has received;
    * sold: packs of customer orders (accepted or dispatched) less the packs
      customers brought back (inspected);
    * pending: packs of open requests (pending or approved), held out of stock.

    The same figure follows from the stock records - the packs the dealer holds
    (free stock plus customer returns held aside) less older open requests that
    hold nothing yet. When the two disagree the smaller one is used and the line is
    flagged ``inconsistent`` for investigation; "can return" is never negative."""
    lots = query_all(
        "SELECT id, finished_good_id, quantity_available FROM distributor_stock "
        "WHERE distributor_id = %s AND product_id = %s AND pack_size = %s ORDER BY id"
        + (" FOR UPDATE" if lock else ""), (dealer_id, product_id, pack_size))
    free = sum(int(l["quantity_available"]) for l in lots)
    held = sum(held_aside(dealer_id, l["finished_good_id"]) for l in lots)
    mine = ("FROM return_requests r JOIN order_items i ON i.id = r.order_item_id "
            "WHERE r.flow = 'DEALER_TO_MANUFACTURER' AND r.requester_id = %s "
            "AND i.product_id = %s AND i.pack_size = %s ")
    key = (dealer_id, product_id, pack_size)
    f = query_one(
        "SELECT "
        "(SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i JOIN orders o ON o.id = i.order_id "
        " WHERE o.buyer_id = %s AND o.order_type = 'DISTRIBUTOR_PURCHASE' AND o.status = 'DELIVERED'"
        " AND i.product_id = %s AND i.pack_size = %s) AS purchased, "
        f"(SELECT COALESCE(SUM(r.quantity), 0) {mine}"
        " AND r.status IN ('RECEIVED', 'INSPECTED', 'COMPLETED')) AS returned, "
        f"(SELECT COALESCE(SUM(r.quantity), 0) {mine}"
        " AND r.status IN ('PENDING', 'APPROVED')) AS pending, "
        f"(SELECT COALESCE(SUM(r.quantity), 0) {mine}"
        " AND r.status IN ('PENDING', 'APPROVED') AND r.stock_taken IS NULL) AS unheld, "
        "(SELECT COALESCE(SUM(a.quantity), 0) FROM order_allocations a "
        " JOIN distributor_stock s ON s.id = a.distributor_stock_id "
        " WHERE s.distributor_id = %s AND s.product_id = %s AND s.pack_size = %s "
        " AND a.status IN ('RESERVED', 'DISPATCHED')) AS sold_out, "
        "(SELECT COALESCE(SUM(r.quantity), 0) FROM return_requests r "
        " JOIN order_items i ON i.id = r.order_item_id "
        " WHERE r.flow = 'CUSTOMER_TO_DEALER' AND r.supplier_id = %s "
        " AND i.product_id = %s AND i.pack_size = %s "
        " AND r.status IN ('INSPECTED', 'COMPLETED')) AS came_back",
        key * 6)
    purchased, returned, pending, unheld = (int(f[k]) for k in
                                            ("purchased", "returned", "pending", "unheld"))
    sold = int(f["sold_out"]) - int(f["came_back"])
    in_stock = free + held
    by_formula = purchased - returned - sold - pending
    by_stock = in_stock - unheld
    return {"purchased": purchased, "received": purchased, "returned": returned,
            "sold": sold, "in_stock": in_stock, "pending": pending,
            "can_return": max(min(by_formula, by_stock), 0),
            "inconsistent": by_formula != by_stock or by_formula < 0}


def _buckets(n):
    return f"{n} bucket" + ("" if n == 1 else "s")


# --- Rules ---------------------------------------------------------------------------------
def _event(request_id, status, user_id, note=None, notify_user=True):
    execute("INSERT INTO return_request_events (request_id, status, note, performed_by) "
            "VALUES (%s, %s, %s, %s)", (request_id, status, (note or None) and note[:TEXT_MAX],
                                        user_id))
    row = query_one("SELECT request_number, request_type, requester_id, supplier_id "
                    "FROM return_requests WHERE id = %s", (request_id,))
    if row is None or not row["request_number"] or not notify_user:
        return
    what = "Damage report" if row["request_type"] == "DAMAGE" else "Return request"
    link = f"/returns/{row['request_number']}"
    if status == "PENDING":
        notify(row["supplier_id"], "RETURN_REQUEST", f"{what} received",
               f"{row['request_number']}: {(note or '')[:200]}", link)
    elif status == "CANCELLED":
        notify(row["supplier_id"], "RETURN_REQUEST", f"{what} cancelled",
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


def _form_list(form, key):
    return form.getlist(key) if hasattr(form, "getlist") else (
        [form[key]] if form.get(key) not in (None, "") else [])


def _int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_request(form):
    """The products chosen on the request form: [{item_id, request_type, quantity,
    reason}]. Several products: checkboxes ``items`` with ``quantity_<id>``,
    ``type_<id>`` and ``reason_<id>`` (the shared ``reason`` / ``request_type``
    fill a blank one). One product: ``item_id``, ``quantity``, ``request_type``,
    ``reason`` (the original form)."""
    common_reason = (form.get("reason") or "").strip()
    common_type = (form.get("request_type") or "").strip()
    if _form_list(form, "items"):
        chosen = []
        for raw in _form_list(form, "items"):
            item_id = _int(raw)
            if item_id is None or item_id in [c["item_id"] for c in chosen]:
                continue
            chosen.append({
                "item_id": item_id,
                "quantity": _int(form.get(f"quantity_{item_id}")),
                "request_type": (form.get(f"type_{item_id}") or common_type or "RETURN").strip(),
                "reason": (form.get(f"reason_{item_id}") or "").strip() or common_reason})
    elif form.get("item_id"):
        chosen = [{"item_id": _int(form.get("item_id")) or 0, "quantity": _int(form.get("quantity")),
                   "request_type": common_type, "reason": common_reason}]
    else:
        chosen = []
    errors = {}
    if not chosen:
        errors["items"] = "Select at least one product to return."
    for c in chosen:
        key = c["item_id"]
        suffix = "" if form.get("item_id") and not _form_list(form, "items") else f"_{key}"
        if c["request_type"] not in TYPES:
            errors[f"request_type{suffix}"] = "Choose return or damaged product."
        if not c["reason"]:
            errors[f"reason{suffix}"] = "Enter the reason."
        elif len(c["reason"]) > TEXT_MAX:
            errors[f"reason{suffix}"] = f"Keep the reason within {TEXT_MAX} characters."
        if not c["quantity"] or c["quantity"] <= 0:
            errors[f"quantity{suffix}"] = "Enter how many packs (a whole number above zero)."
    if errors:
        raise CatalogError(next(iter(errors.values())), field=errors)
    return chosen


def create_request(user, form, file=None):
    """One return request for one or several products of the buyer's delivered
    orders, all from the same seller. Each product is checked on its own against
    the packs bought minus the packs already claimed. Returns the request number."""
    chosen = parse_request(form)
    single = not _form_list(form, "items")
    with transaction():
        items = {}
        for c in sorted(chosen, key=lambda c: c["item_id"]):  # lock in id order
            items[c["item_id"]] = query_one(
                "SELECT i.*, o.buyer_id, o.supplier_id, o.status AS order_status, o.order_type, "
                "o.order_number FROM order_items i JOIN orders o ON o.id = i.order_id "
                "WHERE i.id = %s FOR UPDATE", (c["item_id"],))
        errors = {}
        for c in chosen:
            item, key = items[c["item_id"]], c["item_id"]
            suffix = "" if single else f"_{key}"
            if item is None or item["buyer_id"] != user.id:
                errors["item_id" if single else f"quantity_{key}"] = \
                    "Choose a product from one of your delivered orders."
                continue
            if item["order_status"] != "DELIVERED":
                errors["item_id" if single else f"quantity_{key}"] = \
                    "Returns can be requested only for delivered orders."
                continue
            if item["order_type"] == "DISTRIBUTOR_PURCHASE":
                # Every order of this product and pack size counts, not just this line.
                item["lines"] = _dealer_lines(user.id, item["supplier_id"], item["product_id"],
                                              item["pack_size"])
                bought = sum(int(l["quantity"]) for l in item["lines"])
                claimed = sum(l["claimed"] for l in item["lines"])
                open_packs = bought - claimed
                if c["quantity"] > open_packs:
                    errors[f"quantity{suffix}"] = (
                        f"Only {open_packs} pack(s) of {item['product_name']} "
                        f"{item['pack_size']} can still be returned: {bought} bought, "
                        f"{claimed} already returned or requested.")
                continue
            claimed = query_one(
                "SELECT COALESCE(SUM(quantity), 0) AS n FROM return_requests "
                "WHERE order_item_id = %s AND status NOT IN ('REJECTED', 'CANCELLED')",
                (key,))["n"]
            open_packs = int(item["quantity"]) - int(claimed)
            if c["quantity"] > open_packs:
                errors[f"quantity{suffix}"] = (
                    f"Only {open_packs} pack(s) of {item['product_name']} {item['pack_size']} "
                    f"(order {item['order_number']}) can still be returned: "
                    f"{item['quantity']} bought, {claimed} already returned or requested.")
        if not errors:
            # Dealer -> manufacturer: never more than the dealer still holds. Lines of
            # the same product and pack size share that stock; the stock rows are
            # locked so two requests at once cannot both take the same packs.
            wanted = {}
            for c in chosen:
                item = items[c["item_id"]]
                if item["order_type"] == "DISTRIBUTOR_PURCHASE":
                    wanted.setdefault((item["product_id"], item["pack_size"]), []).append(c)
            for (product_id, pack_size), lines in sorted(wanted.items()):
                stock = dealer_return_stock(user.id, product_id, pack_size, lock=True)
                left = stock["can_return"]
                for c in lines:
                    if c["quantity"] > left:
                        key = c["item_id"]
                        errors["quantity" + ("" if single else f"_{key}")] = (
                            "Return quantity exceeds available inventory. You can return only "
                            f"{_buckets(left)}" + (" more" if left != stock["can_return"] else "")
                            + f" of {items[key]['product_name']} {pack_size} "
                            f"({stock['purchased']} purchased, {stock['returned']} returned, "
                            f"{stock['sold']} sold, {stock['pending']} in pending returns).")
                    left = max(left - c["quantity"], 0)
        if errors:
            raise CatalogError(next(iter(errors.values())), field=errors)
        seen = set()
        for c in chosen:  # a dealer's product (all its orders) can be chosen once
            item = items[c["item_id"]]
            if item.get("lines") is not None:
                key = (item["supplier_id"], item["product_id"], item["pack_size"])
                if key in seen:
                    raise CatalogError(
                        f"{item['product_name']} {item['pack_size']} was chosen twice: choose "
                        "each product once.", field={"items": "Product chosen twice."})
                seen.add(key)
        if len({items[c["item_id"]]["supplier_id"] for c in chosen}) > 1:
            raise CatalogError("Choose products bought from the same seller: each seller "
                               "handles its own return request.",
                               field={"items": "Products from different sellers."})
        image = _image(file)
        group = None
        parts = []
        for c in chosen:
            item = items[c["item_id"]]
            if item.get("lines") is None:
                parts.append((c, item, c["item_id"], c["quantity"]))
                continue
            # A dealer's product bought on several orders: one line per order, oldest
            # order first, each within the packs it still has open.
            left = c["quantity"]
            for line in item["lines"]:
                take = min(left, line["open"])
                if take > 0:
                    parts.append((c, dict(line, product_name=item["product_name"]), line["id"],
                                  take))
                    left -= take
        for c, item, item_id, quantity in parts:
            _, request_id = execute(
                "INSERT INTO return_requests (order_id, order_item_id, flow, requester_id, "
                "supplier_id, request_type, quantity, reason, image_path) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (item["order_id"], item_id, FLOWS[item["order_type"]], user.id,
                 item["supplier_id"], c["request_type"], quantity, c["reason"], image))
            number = f"RET-{request_id:05d}"
            group = group or number
            execute("UPDATE return_requests SET request_number = %s, group_number = %s "
                    "WHERE id = %s", (number, group, request_id))
            if FLOWS[item["order_type"]] == "DEALER_TO_MANUFACTURER":
                row = query_one("SELECT * FROM return_requests WHERE id = %s", (request_id,))
                free, held = _hold_for_return(row, user.id)
                if free + held < quantity:  # stock moved since it was checked
                    raise CatalogError(
                        "Return quantity exceeds available inventory. You can return only "
                        f"{_buckets(free + held)} of {item['product_name']} "
                        f"{item['pack_size']}.", field={f"quantity_{c['item_id']}":
                                                       "Not enough stock."})
            _event(request_id, "PENDING", user.id,
                   f"{TYPES[c['request_type']]} of {quantity} pack(s) requested: "
                   f"{c['reason']}", notify_user=number == group)
    return group


def _lock_request(number, supplier_id):
    row = query_one("SELECT * FROM return_requests WHERE request_number = %s FOR UPDATE",
                    (number,))
    if row is None or row["supplier_id"] != supplier_id:
        raise CatalogError("Request not found.", http_status=404)
    return row


def _lock_group(number, supplier_id):
    """Every line of the request (locked), for the seller only."""
    row = _lock_request(number, supplier_id)
    group = row["group_number"] or row["request_number"]
    return query_all("SELECT * FROM return_requests WHERE COALESCE(group_number, "
                     "request_number) = %s ORDER BY id FOR UPDATE", (group,))


def decide(number, user, approve, response=""):
    """Approve or reject the request (every product still pending in it)."""
    response = (response or "").strip()[:TEXT_MAX]
    if not approve and not response:
        raise CatalogError("Enter the reason for rejecting the request.")
    with transaction():
        lines = [r for r in _lock_group(number, user.id) if r["status"] == "PENDING"]
        if not lines:
            row = _lock_request(number, user.id)
            raise CatalogError(f"This request is already {STATUS_LABELS[row['status']].lower()}.")
        status = "APPROVED" if approve else "REJECTED"
        for n, row in enumerate(lines):
            if not approve:
                _release_hold(row, user.id, "request rejected")
            execute("UPDATE return_requests SET status = %s, response = %s, decided_at = NOW() "
                    "WHERE id = %s", (status, response or None, row["id"]))
            _event(row["id"], status, user.id, response or
                   "Approved: send the packs back to the seller.", notify_user=n == 0)


def _allocations(row):
    return query_all(
        "SELECT * FROM order_allocations WHERE order_item_id = %s AND status = 'DISPATCHED' "
        "ORDER BY id", (row["order_item_id"],))


def _reason(row, text):
    return f"{row['request_number']}: {text}"[:255]


def receive(number, user, note=""):
    """The seller has the returned packs of the request (every approved product).

    Checked against the original order lines when the request was made (bought
    minus already returned), not against what the buyer still has: a dealer may
    have sold the packs before a customer brought them back. Nothing is added to
    anyone's free stock before the inspection, and a request is received once.

    Dealer -> manufacturer: packs the dealer still has in free stock leave it now
    (once), so they cannot be sold as well; packs the dealer had held aside (a
    customer's return not fit for sale) are used first. Packs the dealer no longer
    holds do not block the receipt."""
    with transaction():
        lines = [r for r in _lock_group(number, user.id) if r["status"] == "APPROVED"]
        if not lines:
            raise CatalogError("Only an approved request can be marked as received "
                               "(and only once).")
        for n, row in enumerate(lines):
            detail = f"{row['quantity']} pack(s) received back; waiting for inspection."
            if row["flow"] == "DEALER_TO_MANUFACTURER" and row["stock_taken"] is not None:
                detail += (f" The {row['stock_taken'] + row['held_taken']} pack(s) held for this "
                           "return since the request have left the dealer's stock.")
            elif row["flow"] == "DEALER_TO_MANUFACTURER":  # sent before return holds existed
                free, held = _take_from_dealer(row, user.id)
                detail += (f" From the dealer's stock: {free} out of free stock, {held} held "
                           f"aside, {int(row['quantity']) - free - held} no longer in it.")
            execute("UPDATE return_requests SET status = 'RECEIVED', received_at = NOW() "
                    "WHERE id = %s", (row["id"],))
            _event(row["id"], "RECEIVED", user.id,
                   ((note or "").strip() + " " + detail).strip()[:TEXT_MAX], notify_user=n == 0)


def _first_lot_sql(column):
    return ("(SELECT a.{0} FROM order_allocations a WHERE a.order_item_id = r.order_item_id "
            "AND a.status = 'DISPATCHED' ORDER BY a.id LIMIT 1)").format(column)


def held_aside(dealer_id, finished_good_id):
    """Packs of a production lot the dealer took back from customers but did not put
    back on sale (quarantined, damaged, expired), less those already sent back to
    the manufacturer."""
    taken_in = query_one(
        "SELECT COALESCE(SUM(r.quantity - COALESCE(r.qty_sellable, "
        "IF(r.request_type = 'RETURN', r.quantity, 0))), 0) AS n FROM return_requests r "
        f"JOIN distributor_stock s ON s.id = {_first_lot_sql('distributor_stock_id')} "
        "WHERE r.flow = 'CUSTOMER_TO_DEALER' AND r.supplier_id = %s "
        "AND r.status IN ('INSPECTED', 'COMPLETED') AND s.finished_good_id = %s",
        (dealer_id, finished_good_id))["n"]
    sent_back = query_one(
        "SELECT COALESCE(SUM(r.held_taken), 0) AS n FROM return_requests r "
        "WHERE r.flow = 'DEALER_TO_MANUFACTURER' AND r.requester_id = %s "
        f"AND {_first_lot_sql('finished_good_id')} = %s", (dealer_id, finished_good_id))["n"]
    return max(int(taken_in) - int(sent_back), 0)


def _take_from_dealer(row, user_id):
    """Dealer -> manufacturer receipt: take the packs out of the dealer's stock once.
    Returns (packs from free stock, packs from those held aside)."""
    free_total = held_total = 0
    used = {}  # packs held aside already taken in this receipt, per lot
    left = int(row["quantity"])
    for a in _allocations(row):
        if left <= 0:
            break
        packs = min(left, int(a["quantity"]))
        left -= packs
        stock = query_one(
            "SELECT * FROM distributor_stock WHERE distributor_id = %s AND finished_good_id = %s "
            "FOR UPDATE", (row["requester_id"], a["finished_good_id"]))
        if stock is None:
            continue
        lot = a["finished_good_id"]
        from_held = max(min(packs, held_aside(row["requester_id"], lot) - used.get(lot, 0)), 0)
        used[lot] = used.get(lot, 0) + from_held
        from_free = min(packs - from_held, int(stock["quantity_available"]))
        if from_free > 0:
            execute("UPDATE distributor_stock SET quantity_available = quantity_available - %s, "
                    "quantity_received = quantity_received - %s WHERE id = %s",
                    (from_free, from_free, stock["id"]))
            distributor_stock._record(row["requester_id"], user_id, stock["id"],
                                      distributor_stock.RETURN, -from_free,
                                      int(stock["quantity_available"]) - from_free, None,
                                      _reason(row, "returned to the manufacturer"), row["id"])
        if from_held > 0:
            distributor_stock._record(row["requester_id"], user_id, stock["id"],
                                      distributor_stock.RETURN, 0,
                                      int(stock["quantity_available"]) - from_free, None,
                                      _reason(row, f"{from_held} held-aside pack(s) returned "
                                                   "to the manufacturer"), row["id"])
        free_total += from_free
        held_total += from_held
    execute("UPDATE return_requests SET stock_taken = %s, held_taken = %s WHERE id = %s",
            (free_total, held_total, row["id"]))
    return free_total, held_total


def _hold_for_return(row, user_id):
    """Dealer -> manufacturer request: take its packs out of the dealer's free stock
    now (packs held aside from customer returns first), from the batches the order
    line delivered, then other batches of the same product and pack size. Each
    movement names the request. Returns (packs from free stock, from held aside)."""
    item = query_one("SELECT product_id, pack_size FROM order_items WHERE id = %s",
                     (row["order_item_id"],))
    own = [a["finished_good_id"] for a in _allocations(row)]
    lots = query_all(
        "SELECT * FROM distributor_stock WHERE distributor_id = %s AND product_id = %s "
        "AND pack_size = %s ORDER BY id FOR UPDATE",
        (row["requester_id"], item["product_id"], item["pack_size"]))
    lots.sort(key=lambda l: (l["finished_good_id"] not in own,
                             own.index(l["finished_good_id"]) if l["finished_good_id"] in own
                             else 0, l["id"]))
    left = int(row["quantity"])
    free_total = held_total = 0
    first_lot = own[0] if own else None
    for lot in lots:
        if left <= 0:
            break
        # Held-aside packs are counted against the request's first batch (held_aside()).
        from_held = 0
        if lot["finished_good_id"] == first_lot:
            from_held = min(left, held_aside(row["requester_id"], lot["finished_good_id"]))
        from_free = min(left - from_held, int(lot["quantity_available"]))
        balance = int(lot["quantity_available"]) - from_free
        if from_free > 0:
            execute("UPDATE distributor_stock SET quantity_available = quantity_available - %s, "
                    "quantity_received = quantity_received - %s WHERE id = %s",
                    (from_free, from_free, lot["id"]))
            distributor_stock._record(row["requester_id"], user_id, lot["id"],
                                      distributor_stock.RETURN, -from_free, balance, None,
                                      _reason(row, "held for the return to the manufacturer"),
                                      row["id"])
        if from_held > 0:
            distributor_stock._record(row["requester_id"], user_id, lot["id"],
                                      distributor_stock.RETURN, 0, balance, None,
                                      _reason(row, f"{from_held} held-aside pack(s) held for the "
                                                   "return to the manufacturer"), row["id"])
        free_total += from_free
        held_total += from_held
        left -= from_free + from_held
    execute("UPDATE return_requests SET stock_taken = %s, held_taken = %s WHERE id = %s",
            (free_total, held_total, row["id"]))
    return free_total, held_total


def _release_hold(row, user_id, why):
    """A rejected or cancelled dealer -> manufacturer request: put back exactly the
    packs held for it, into the batches they came from. Nothing more: no new stock.
    Only for a request whose packs are still held (pending or approved)."""
    if row["flow"] != "DEALER_TO_MANUFACTURER" or row["stock_taken"] is None:
        return 0
    moved = query_all(
        "SELECT stock_id, -SUM(quantity_change) AS n FROM distributor_stock_movements "
        "WHERE return_request_id = %s GROUP BY stock_id ORDER BY stock_id", (row["id"],))
    back = 0
    for m in moved:
        packs = int(m["n"])
        if packs <= 0:
            continue
        stock = query_one("SELECT * FROM distributor_stock WHERE id = %s FOR UPDATE",
                          (m["stock_id"],))
        execute("UPDATE distributor_stock SET quantity_available = quantity_available + %s, "
                "quantity_received = quantity_received + %s WHERE id = %s",
                (packs, packs, stock["id"]))
        distributor_stock._record(row["requester_id"], user_id, stock["id"],
                                  distributor_stock.RETURN, packs,
                                  int(stock["quantity_available"]) + packs, None,
                                  _reason(row, f"{why}: held packs released for sale"), row["id"])
        back += packs
    # Held-aside packs become held aside again (held_aside() counts held_taken).
    execute("UPDATE return_requests SET stock_taken = 0, held_taken = 0 WHERE id = %s",
            (row["id"],))
    return back


def cancel(number, user, note=""):
    """The buyer withdraws a request the seller has not received yet. A dealer's
    held packs go back on sale. A received request can no longer be cancelled."""
    with transaction():
        first = query_one("SELECT * FROM return_requests WHERE request_number = %s FOR UPDATE",
                          (number,))
        if first is None or first["requester_id"] != user.id:
            raise CatalogError("Request not found.", http_status=404)
        group = first["group_number"] or first["request_number"]
        lines = query_all("SELECT * FROM return_requests WHERE COALESCE(group_number, "
                          "request_number) = %s ORDER BY id FOR UPDATE", (group,))
        if any(r["status"] not in OPEN + CLOSED_UNUSED for r in lines):
            raise CatalogError("The seller has already received the packs, so the request "
                               "can no longer be cancelled.")
        open_lines = [r for r in lines if r["status"] in OPEN]
        if not open_lines:
            raise CatalogError(f"This request is already "
                               f"{STATUS_LABELS[overall_status(lines)].lower()}.")
        note = (note or "").strip()[:TEXT_MAX]
        for n, row in enumerate(open_lines):
            released = _release_hold(row, user.id, "request cancelled")
            execute("UPDATE return_requests SET status = 'CANCELLED' WHERE id = %s", (row["id"],))
            text = "Cancelled by the buyer before the packs were received."
            if released:
                text += f" {released} held pack(s) are back on sale."
            _event(row["id"], "CANCELLED", user.id, (text + (" " + note if note else ""))[:TEXT_MAX],
                   notify_user=n == 0)


def expired_on(row):
    """The earliest expiry date of the batches the order line came from, if past."""
    found = query_one(
        "SELECT MIN(b.expiry_date) AS d FROM order_allocations a "
        "LEFT JOIN finished_goods_inventory g ON g.id = a.finished_good_id "
        "LEFT JOIN distributor_stock s ON s.id = a.distributor_stock_id "
        "JOIN production_batches b ON b.id = COALESCE(g.batch_id, s.batch_id) "
        "WHERE a.order_item_id = %s AND a.status = 'DISPATCHED'", (row["order_item_id"],))
    day = found and found["d"]
    return day if day and day < date.today() else None


def parse_inspection(form, quantity):
    """{condition: packs} and opened packs from the inspection form."""
    errors, counts = {}, {}
    for key, column in CONDITION_COLUMNS.items():
        raw = str(form.get(column) or "0").strip() or "0"
        try:
            value = int(raw)
        except ValueError:
            value = -1
        if value < 0 or value > quantity:
            errors[column] = f"Enter a whole number of packs from 0 to {quantity}."
        counts[key] = max(value, 0)
    raw = str(form.get("opened_packs") or "0").strip() or "0"
    try:
        opened = int(raw)
    except ValueError:
        opened = -1
    if opened < 0 or opened > quantity:
        errors["opened_packs"] = f"Enter a whole number of packs from 0 to {quantity}."
    if errors:
        raise CatalogError(next(iter(errors.values())), field=errors)
    if sum(counts.values()) != quantity:
        raise CatalogError(
            f"Classify all {quantity} returned pack(s): the counts add up to "
            f"{sum(counts.values())}.", field={"qty_sellable": "The counts must add up."})
    if counts["SELLABLE"] > quantity - opened:
        raise CatalogError(
            f"Opened buckets cannot go back to sellable stock: at most {quantity - opened} "
            "pack(s) can be sellable. Classify opened packs as quarantined or damaged.",
            field={"qty_sellable": "Too many sellable packs."})
    return counts, opened


def inspect(number, user, form):
    """Record the inspection; only SELLABLE packs go back into the seller's free stock,
    once (the request leaves RECEIVED in the same transaction)."""
    note = (form.get("inspection_note") or "").strip()[:TEXT_MAX]
    with transaction():
        row = _lock_request(number, user.id)
        if row["status"] != "RECEIVED":
            raise CatalogError("Inspect the packs after they are received (and only once).")
        counts, opened = parse_inspection(form, int(row["quantity"]))
        expired = expired_on(row)
        if expired and counts["SELLABLE"]:
            raise CatalogError(f"The batch expired on {expired:%d %b %Y}: these packs cannot be "
                               "sold again. Classify them as expired.",
                               field={"qty_sellable": "Expired batch."})
        sellable = counts["SELLABLE"]
        kept = int(row["quantity"]) - sellable
        held = ", ".join(f"{n} {CONDITIONS[k].lower()}" for k, n in counts.items()
                         if n and k != "SELLABLE")
        left = sellable
        for a in _allocations(row):
            if left <= 0:
                break
            packs = min(left, int(a["quantity"]))
            if row["flow"] == "CUSTOMER_TO_DEALER":
                stock = query_one("SELECT * FROM distributor_stock WHERE id = %s FOR UPDATE",
                                  (a["distributor_stock_id"],))
                packs = min(packs, int(stock["quantity_dispatched"]))
                if packs > 0:
                    distributor_stock._move(row["supplier_id"], user.id, stock["id"], packs,
                                            distributor_stock.RETURN, "quantity_dispatched",
                                            "quantity_available", None,
                                            _reason(row, "inspected, back in sellable stock"))
            else:
                inventory._move_packs(row["supplier_id"], user.id, a["finished_good_id"], packs,
                                      "RETURN", "quantity_dispatched", "quantity_available",
                                      _reason(row, "inspected, back in sellable stock"))
            left -= packs
        if kept:
            _record_held(row, user.id, kept, held)
        execute(
            "UPDATE return_requests SET status = 'INSPECTED', inspected_at = NOW(), "
            "inspected_by = %s, opened_packs = %s, qty_sellable = %s, qty_quarantined = %s, "
            "qty_damaged = %s, qty_expired = %s, inspection_note = %s WHERE id = %s",
            (user.id, opened, counts["SELLABLE"], counts["QUARANTINED"], counts["DAMAGED"],
             counts["EXPIRED"], note or None, row["id"]))
        summary = f"Inspected: {sellable} sellable (back in free stock)" + (
            f"; {held} (not for sale)" if held else "") + "."
        _event(row["id"], "INSPECTED", user.id, (summary + (" " + note if note else ""))[:TEXT_MAX])


def _record_held(row, user_id, packs, held):
    """Packs received back but not for sale: a movement with no change to the free
    stock, so the return is still visible in the stock history."""
    a = (_allocations(row) or [None])[0]
    reason = _reason(row, f"{packs} pack(s) received back, held - not for sale ({held})")
    if a is None:
        return
    if row["flow"] == "CUSTOMER_TO_DEALER":
        stock = query_one("SELECT * FROM distributor_stock WHERE id = %s",
                          (a["distributor_stock_id"],))
        distributor_stock._record(row["supplier_id"], user_id, stock["id"],
                                  distributor_stock.RETURN, 0, int(stock["quantity_available"]),
                                  None, reason)
    else:
        lot = query_one("SELECT * FROM finished_goods_inventory WHERE id = %s",
                        (a["finished_good_id"],))
        inventory.record_movement(row["supplier_id"], user_id, inventory.FINISHED_GOOD, "RETURN",
                                  0, lot["quantity_available"], inventory.PACK_UNIT,
                                  finished_good_id=lot["id"], batch_id=lot["batch_id"],
                                  reason=reason)


def close_without_refund(number, user, note=""):
    """An inspected return with nothing to refund (e.g. the order was never paid)."""
    from modules import refunds

    note = (note or "").strip()[:TEXT_MAX]
    with transaction():
        row = _lock_request(number, user.id)
        if row["status"] != "INSPECTED":
            raise CatalogError("Only an inspected return can be closed.")
        if query_one("SELECT id FROM refunds WHERE return_request_id = %s", (row["id"],)):
            raise CatalogError("A refund was already approved for this return; pay it or "
                               "record it as failed.")
        if refunds.refundable(row)["limit"] > 0 and not note:
            raise CatalogError("This order was paid: approve a refund, or give the reason for "
                               "closing it without one.")
        execute("UPDATE return_requests SET status = 'COMPLETED', completed_at = NOW() "
                "WHERE id = %s", (row["id"],))
        _event(row["id"], "COMPLETED", user.id, ("Closed without a refund. " + note).strip())


def complete_with_refund(row_id, user_id, refund_number):
    """Called by modules/refunds.py when the refund is paid."""
    execute("UPDATE return_requests SET status = 'COMPLETED', completed_at = NOW() "
            "WHERE id = %s AND status = 'INSPECTED'", (row_id,))
    _event(row_id, "COMPLETED", user_id, f"Refund {refund_number} paid.")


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
    for section in sections:
        section["groups"] = group_rows(section["rows"])
        if status:  # a request shows when any of its products has the status
            section["groups"] = [g for g in section["groups"]
                                 if any(r["status"] == status for r in g["lines"])]
    return render_template("returns/index.html", sections=sections, status=status,
                           labels=STATUS_LABELS, types=TYPES,
                           can_request=current_user.role in REQUESTERS)


@returns_bp.route("/returns/new", methods=["GET", "POST"])
@role_required(*REQUESTERS)
def new():
    items = returnable_items(current_user.id)
    form, errors = request.form.to_dict() if request.method == "POST" else {}, {}
    selected = set(request.form.getlist("items")) if request.method == "POST" else set()
    if form.get("item_id"):
        selected.add(str(form["item_id"]))
    if request.method == "GET" and request.args.get("item"):
        selected.add(request.args["item"])
    if request.method == "POST":
        try:
            number = create_request(current_user, request.form, request.files.get("image"))
        except CatalogError as exc:
            errors = exc.field if isinstance(exc.field, dict) else {"form": exc.message}
            flash(exc.message, "danger")
        else:
            flash(f"Request {number} was sent to the seller.", "success")
            return redirect(url_for("returns.detail", number=number))
    for i in items:  # a link to one order line selects the product's row
        if any(str(m) in selected for m in i["members"]):
            selected.add(str(i["item_id"]))
    dealer_form = bool(items) and all(i["stock"] for i in items)
    return render_template("returns/new.html", items=items, form=form, errors=errors,
                           selected=selected, types=TYPES, dealer_form=dealer_form), \
        400 if errors else 200


@returns_bp.route("/returns/<number>")
@role_required(ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER)
def detail(number):
    from modules import refunds

    _request_or_404(number)
    lines = get_group(number)
    for line in lines:
        line["refund"] = refunds.for_return(line["id"])
        line["refundable"] = (refunds.refundable(line) if line["status"] == "INSPECTED"
                              and line["refund"] is None else None)
        line["expired"] = expired_on(line) if line["status"] == "RECEIVED" else None
    stock = {}
    for line in lines:  # the dealer's figures, the same as on the dealer's own pages
        key = (line["product_id"], line["pack_size"])
        if line["flow"] == "DEALER_TO_MANUFACTURER" and key not in stock:
            stock[key] = dealer_return_stock(line["requester_id"], *key)
        line["dealer_stock"] = stock.get(key)
    first = lines[0]
    return render_template("returns/detail.html", r=first, lines=lines,
                           number=first["group_ref"], status=overall_status(lines),
                           events=group_events(lines), labels=STATUS_LABELS, types=TYPES,
                           conditions=CONDITIONS, columns=CONDITION_COLUMNS,
                           flow_label=FLOW_LABELS[first["flow"]],
                           is_seller=current_user.id == first["supplier_id"],
                           refund_labels=refunds.STATUS_LABELS,
                           any_status=lambda st: any(l["status"] == st for l in lines))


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


@returns_bp.route("/returns/<number>/cancel", methods=["POST"])
@role_required(*REQUESTERS)
def cancel_view(number):
    """The buyer cancels the request before the seller has received the packs."""
    try:
        cancel(number, current_user, request.form.get("response", ""))
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(f"Request {number} cancelled.", "success")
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
    if decision == "receive":
        return _seller_action(number, lambda: receive(number, current_user, note),
                              f"Request {number}: packs received. Inspect them next.")
    if decision == "inspect":
        return _seller_action(number, lambda: inspect(number, current_user, request.form),
                              f"Request {number} inspected; sellable packs are back in stock.")
    if decision == "close":
        return _seller_action(number, lambda: close_without_refund(number, current_user, note),
                              f"Request {number} closed without a refund.")
    abort(404)

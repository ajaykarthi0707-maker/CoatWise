"""
CoatWise - Product ratings and reviews.

Only a customer who has received a product can review it: the review is tied
to one delivered customer order (DEALER_PURCHASE) that contains the product,
and the database allows one review per order and product. Submitting again
for the same purchase edits that review instead of adding a second one.

Ratings (average and count) are shown to customers, dealers and
manufacturers. Any signed-in user except the author can report a review as
inappropriate, once; the administrators are notified.
"""

from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import CatalogError
from modules.notifications import notify, notify_admins
from modules.role_management import (ROLE_ADMIN, ROLE_DEALER, ROLE_DISTRIBUTOR,
                                     ROLE_MANUFACTURER, role_required)

reviews_bp = Blueprint("reviews", __name__)

TEXT_MAX = 1000
REASON_MAX = 300
CUSTOMER_ORDER = "DEALER_PURCHASE"  # a customer's order with a dealer
VIEWERS = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER, ROLE_ADMIN)


# --- Reading --------------------------------------------------------------------------------
def ratings_for(product_ids):
    """{product_id: {"avg": Decimal('4.5'), "count": 25}} for the products that have reviews."""
    ids = sorted({int(i) for i in product_ids if i})
    if not ids:
        return {}
    rows = query_all(
        "SELECT product_id, AVG(rating) AS avg_rating, COUNT(*) AS n FROM product_reviews "
        f"WHERE product_id IN ({', '.join(['%s'] * len(ids))}) GROUP BY product_id", tuple(ids))
    return {r["product_id"]: {"avg": Decimal(r["avg_rating"]).quantize(Decimal("0.1"),
                                                                      ROUND_HALF_UP),
                              "count": r["n"]} for r in rows}


def rating_of(product_id):
    return ratings_for([product_id]).get(int(product_id), {"avg": None, "count": 0})


def reviews_of(product_id, viewer_id=None):
    rows = query_all(
        "SELECT r.*, u.full_name AS customer_name, o.order_number, "
        "(SELECT COUNT(*) FROM review_reports x WHERE x.review_id = r.id) AS reports, "
        "EXISTS (SELECT 1 FROM review_reports x WHERE x.review_id = r.id "
        "AND x.reporter_id = %s) AS reported_by_me "
        "FROM product_reviews r JOIN users u ON u.id = r.customer_id "
        "JOIN orders o ON o.id = r.order_id WHERE r.product_id = %s "
        "ORDER BY r.updated_at DESC, r.id DESC", (viewer_id or 0, product_id))
    return rows


def distribution(product_id):
    """How many reviews gave each star rating (5 down to 1)."""
    counts = {r["rating"]: r["n"] for r in query_all(
        "SELECT rating, COUNT(*) AS n FROM product_reviews WHERE product_id = %s "
        "GROUP BY rating", (product_id,))}
    return [(stars, counts.get(stars, 0)) for stars in range(5, 0, -1)]


def purchases(customer_id, product_id=None, order_id=None):
    """The customer's delivered purchases of a product, each with its review (if any)."""
    sql = ("SELECT DISTINCT o.id AS order_id, o.order_number, o.delivered_at, i.product_id, "
           "i.product_name, i.product_code, r.id AS review_id, r.rating "
           "FROM orders o JOIN order_items i ON i.order_id = o.id "
           "LEFT JOIN product_reviews r ON r.order_id = o.id AND r.product_id = i.product_id "
           "WHERE o.buyer_id = %s AND o.order_type = %s AND o.status = 'DELIVERED'")
    params = [customer_id, CUSTOMER_ORDER]
    if product_id is not None:
        sql += " AND i.product_id = %s"
        params.append(product_id)
    if order_id is not None:
        sql += " AND o.id = %s"
        params.append(order_id)
    return query_all(sql + " ORDER BY o.delivered_at DESC, o.id DESC", tuple(params))


def _purchase(customer_id, order_number, product_id):
    order = query_one("SELECT id FROM orders WHERE order_number = %s", (order_number,))
    rows = purchases(customer_id, product_id, order["id"]) if order else []
    if not rows:
        raise CatalogError("You can review a product only after you have received it in "
                           "one of your orders.", http_status=403)
    return rows[0]


# --- Writing --------------------------------------------------------------------------------
def validate(form):
    errors = {}
    try:
        rating = int(form.get("rating") or 0)
    except ValueError:
        rating = 0
    if not 1 <= rating <= 5:
        errors["rating"] = "Choose a rating from 1 to 5 stars."
    text = (form.get("review_text") or "").strip()
    if len(text) > TEXT_MAX:
        errors["review_text"] = f"Keep the review to {TEXT_MAX} characters."
    return rating, text, errors


def save_review(customer, order_number, product_id, form):
    """Add the customer's review of one purchase, or edit it. Returns True if new."""
    rating, text, errors = validate(form)
    if errors:
        raise CatalogError(next(iter(errors.values())), field=errors)
    with transaction():
        purchase = _purchase(customer.id, order_number, product_id)
        if purchase["review_id"]:
            execute("UPDATE product_reviews SET rating = %s, review_text = %s "
                    "WHERE id = %s AND customer_id = %s",
                    (rating, text or None, purchase["review_id"], customer.id))
            return False
        execute("INSERT INTO product_reviews (product_id, order_id, customer_id, rating, "
                "review_text) VALUES (%s, %s, %s, %s, %s)",
                (product_id, purchase["order_id"], customer.id, rating, text or None))
        people = query_one(
            "SELECT o.supplier_id, p.manufacturer_id FROM orders o JOIN products p "
            "ON p.id = %s WHERE o.id = %s", (product_id, purchase["order_id"]))
        for user_id in {people["supplier_id"], people["manufacturer_id"]}:
            notify(user_id, "REVIEW", f"New {rating}-star review",
                   f"{purchase['product_name']}: " + (text[:150] or "(rating only)"),
                   f"/reviews/product/{product_id}")
    return True


def report_review(review_id, user, reason):
    reason = (reason or "").strip()
    if not reason:
        raise CatalogError("Please say why this review is inappropriate.")
    review = query_one("SELECT r.*, p.product_name FROM product_reviews r "
                       "JOIN products p ON p.id = r.product_id WHERE r.id = %s", (review_id,))
    if review is None:
        raise CatalogError("Review not found.", http_status=404)
    if review["customer_id"] == user.id:
        raise CatalogError("You cannot report your own review.")
    with transaction():
        count, _ = execute("INSERT IGNORE INTO review_reports (review_id, reporter_id, reason) "
                           "VALUES (%s, %s, %s)", (review_id, user.id, reason[:REASON_MAX]))
        if not count:
            raise CatalogError("You have already reported this review.")
        notify_admins("REVIEW", "Review reported",
                      f"{review['product_name']}: {reason[:150]}",
                      f"/reviews/product/{review['product_id']}")
    return review


# --- Routes ---------------------------------------------------------------------------------
def _product_or_404(product_id):
    product = query_one(
        "SELECT p.*, u.company_name AS manufacturer_name FROM products p "
        "JOIN users u ON u.id = p.manufacturer_id WHERE p.id = %s", (product_id,))
    if product is None:
        abort(404)
    if current_user.role == ROLE_MANUFACTURER and product["manufacturer_id"] != current_user.id:
        abort(404)
    return product


@reviews_bp.route("/reviews/product/<int:product_id>")
@login_required
@role_required(*VIEWERS)
def product(product_id):
    item = _product_or_404(product_id)
    mine = (purchases(current_user.id, product_id)
            if current_user.role == ROLE_DEALER else [])
    return render_template("reviews/product.html", product=item, rating=rating_of(product_id),
                           spread=distribution(product_id),
                           reviews=reviews_of(product_id, current_user.id), purchases=mine)


@reviews_bp.route("/reviews/write/<number>/<int:product_id>", methods=["GET", "POST"])
@login_required
@role_required(ROLE_DEALER)
def write(number, product_id):
    try:
        purchase = _purchase(current_user.id, number, product_id)
    except CatalogError:
        abort(404)
    existing = (query_one("SELECT * FROM product_reviews WHERE id = %s",
                          (purchase["review_id"],)) if purchase["review_id"] else None)
    form = {"rating": str(existing["rating"]) if existing else "",
            "review_text": (existing or {}).get("review_text") or ""}
    errors = {}
    if request.method == "POST":
        form = {"rating": request.form.get("rating", ""),
                "review_text": request.form.get("review_text", "")}
        try:
            new = save_review(current_user, number, product_id, request.form)
        except CatalogError as exc:
            errors = exc.field if isinstance(exc.field, dict) else {}
            flash(exc.message, "danger")
        else:
            flash("Thank you, your review has been published." if new
                  else "Your review has been updated.", "success")
            return redirect(url_for("reviews.product", product_id=product_id))
    return render_template("reviews/write.html", purchase=purchase, existing=existing,
                           form=form, errors=errors, text_max=TEXT_MAX), (400 if errors else 200)


@reviews_bp.route("/reviews/<int:review_id>/report", methods=["POST"])
@login_required
@role_required(*VIEWERS)
def report(review_id):
    try:
        review = report_review(review_id, current_user, request.form.get("reason"))
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
        row = query_one("SELECT product_id FROM product_reviews WHERE id = %s", (review_id,))
        return redirect(url_for("reviews.product", product_id=row["product_id"]))
    flash("Thank you. The review has been reported to the administrators.", "success")
    return redirect(url_for("reviews.product", product_id=review["product_id"]))


def reviewed_products(order_id):
    """Product ids already reviewed in one order (for the order page buttons)."""
    return {r["product_id"] for r in query_all(
        "SELECT product_id FROM product_reviews WHERE order_id = %s", (order_id,))}

"""Notification Centre, Product Ratings & Reviews and Contact Support.
Run with:  python -m pytest -v tests/test_engagement.py"""
import io
import re
from datetime import date, timedelta

import pymysql
import pytest

from database import db
from tests.conftest import ADMIN_EMAIL
from tests.test_customer_roles import (delivered_customer_order, priced_stock,
                                       second_customer)
from tests.test_payments import (complete, confirmed_customer_order,  # noqa: F401
                                 gateway, start)
from tests.test_phase3 import create_material, maker  # noqa: F401  (maker is a fixture)
from tests.test_phase6 import dealer, distributor, line, place  # noqa: F401  (fixtures)
from tests.test_stage5_6 import page

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def flashes(client, response=None):
    """The flash messages a (not followed) redirect left in the session, consumed."""
    with client.session_transaction() as session:
        return " ".join(message for _, message in session.pop("_flashes", []))


def notes(app, user_id):
    with app.app_context():
        return db.query_all("SELECT * FROM notifications WHERE user_id = %s ORDER BY id",
                            (user_id,))


def titles(app, user_id):
    return [n["title"] for n in notes(app, user_id)]


def unread(app, user_id):
    return sum(1 for n in notes(app, user_id) if not n["is_read"])


def main(html):
    """The page body without the top bar (whose bell lists recent notifications)."""
    return html[html.index('id="cw-main"'):]


def bell_count(html):
    match = re.search(r'class="cw-bell-count">([^<]+)<', html)
    return int(match[1]) if match else 0


@pytest.fixture()
def admin(app, actions):
    actions.create_admin()
    client = app.test_client()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=client).status_code == 302
    return client


# =========================================================================================
# Notification Centre
# =========================================================================================
def test_order_events_notify_each_role(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    product, _ = priced_stock(app, client, maker, dist)
    # The manufacturer was told about the dealer's order and its delivery.
    assert {"New order received", "Order delivered"} <= set(titles(app, maker["id"]))
    assert {"Order confirmed", "Order dispatched", "Order delivered"} <= set(
        titles(app, dist_user["id"]))

    order = delivered_customer_order(app, dist, customer, dist_user, product)
    mine = titles(app, customer_user["id"])
    assert mine == ["Order confirmed", "Order dispatched", "Order delivered"]
    assert titles(app, dist_user["id"]).count("New order received") == 1
    # Links point at the order; the bell shows the unread count.
    assert all(n["link"] == f"/orders/{order['order_number']}"
               for n in notes(app, customer_user["id"]))
    html = page(customer, "/dashboard/dealer")
    assert bell_count(html) == 3 and "3 unread notifications" in html
    assert "View all notifications (3 unread)" in html


def test_read_unread_open_and_mark_all(app, client, maker, distributor, dealer, actions):
    dist, dist_user = distributor
    customer, customer_user = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product)
    first, second, third = notes(app, customer_user["id"])

    response = customer.post(f"/notifications/{first['id']}/read")
    assert response.status_code == 302
    assert unread(app, customer_user["id"]) == 2
    html = main(page(customer, "/dealer/notifications?state=unread"))
    assert "Order dispatched" in html and "Order confirmed" not in html
    assert "Order confirmed" in main(page(customer, "/dealer/notifications?state=read"))

    # Opening a notification marks it read and goes to the order.
    response = customer.get(f"/notifications/{second['id']}/open")
    assert response.headers["Location"].endswith(f"/orders/{order['order_number']}")
    assert unread(app, customer_user["id"]) == 1

    # Someone else's notification: not found, and nothing changes.
    other, _ = second_customer(app, actions)
    assert other.get(f"/notifications/{third['id']}/open").status_code == 404
    assert other.post(f"/notifications/{third['id']}/read").status_code == 404
    assert unread(app, customer_user["id"]) == 1
    assert "No updates yet." in page(other, "/notifications")

    customer.post("/notifications/read-all")
    assert unread(app, customer_user["id"]) == 0
    assert bell_count(page(customer, "/dashboard/dealer")) == 0
    # History is kept.
    assert len(notes(app, customer_user["id"])) == 3


def test_payment_cancellation_and_return_notifications(app, gateway, client, maker,
                                                       distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    order = confirmed_customer_order(app, client, maker, dist, dist_user, customer, packs=1)

    txn = start(customer, order)
    customer.post(f"/payments/{txn}/failed", data={"reason": "Card declined"})
    assert "Payment failed" in titles(app, customer_user["id"])
    txn2 = start(customer, order)
    complete(app, gateway, customer, txn2)
    assert "Payment successful" in titles(app, customer_user["id"])
    received = [n for n in notes(app, dist_user["id"]) if n["title"] == "Payment received"]
    assert len(received) == 1 and received[0]["link"] == f"/payments/{txn2}"

    customer.post(f"/orders/{order['order_number']}/cancel-request",
                  data={"reason": "Ordered by mistake"})
    assert "Cancellation request received" in titles(app, dist_user["id"])
    dist.post(f"/orders/{order['order_number']}/cancel-request/reject",
              data={"response": "Already packed"})
    assert "Cancellation request rejected" in titles(app, customer_user["id"])

    # A return request on a delivered order reaches the dealer.
    product = db_product(app, order)
    delivered = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    with app.app_context():
        item = db.query_one("SELECT id FROM order_items WHERE order_id = "
                            "(SELECT id FROM orders WHERE order_number = %s)",
                            (delivered["order_number"],))
    response = customer.post("/returns/new", data={
        "item_id": item["id"], "request_type": "DAMAGE", "quantity": "1",
        "reason": "Can dented"})
    assert response.status_code == 302
    assert "Damage report received" in titles(app, dist_user["id"])


def db_product(app, order):
    with app.app_context():
        return db.query_one(
            "SELECT p.* FROM products p JOIN order_items i ON i.product_id = p.id "
            "JOIN orders o ON o.id = i.order_id WHERE o.order_number = %s",
            (order["order_number"],))


def test_low_stock_and_expiry_alerts_are_sent_once(app, client, maker, distributor):
    material = create_material(client, material_code="RM-LOW", material_name="Calcite Filler",
                               opening_stock="10", minimum_stock="50")
    page(client, "/notifications")
    page(client, "/notifications")
    low = [n for n in notes(app, maker["id"]) if n["kind"] == "LOW_STOCK"]
    assert len(low) == 1 and low[0]["title"] == "Low stock: Calcite Filler"
    assert low[0]["link"] == f"/manufacturer/raw-materials/{material['id']}"

    # Restocked: the alert is released, so a later shortage alerts again.
    client.post(f"/manufacturer/inventory/raw-materials/{material['id']}/purchase",
                data={"quantity": "100", "unit_price": "310", "supplier_name": "Kronos",
                      "reference": "PO-1"})
    page(client, "/notifications")
    with app.app_context():
        assert db.query_one("SELECT dedupe_key FROM notifications WHERE id = %s",
                            (low[0]["id"],))["dedupe_key"] is None

    dist, dist_user = distributor
    product, batch = priced_stock(app, client, maker, dist)
    with app.app_context():
        db.execute("UPDATE production_batches SET expiry_date = %s WHERE id = %s",
                   (date.today() + timedelta(days=5), batch["id"]))
    html = page(dist, "/notifications")
    page(dist, "/notifications")
    expiring = [n for n in notes(app, dist_user["id"]) if n["kind"] == "EXPIRY"]
    assert len(expiring) == 1 and expiring[0]["title"] == "Batch expiring soon"
    assert "Batch expiring soon" in html
    # Low stock for the dealer: 3 packs is at or below the warning level.
    assert any(n["kind"] == "LOW_STOCK" for n in notes(app, dist_user["id"]))


def test_notification_pages_are_for_business_users(app, client, admin):
    assert client.get("/notifications").status_code == 302  # signed out -> login
    assert admin.get("/notifications").status_code == 403
    assert admin.post("/notifications/read-all").status_code == 403


# =========================================================================================
# Ratings and reviews
# =========================================================================================
def review(customer, order, product, rating="5", text="Excellent coverage."):
    return customer.post(f"/reviews/write/{order['order_number']}/{product['id']}",
                         data={"rating": rating, "review_text": text})


def test_only_customers_who_received_the_product_can_review(app, client, maker, distributor,
                                                            dealer, actions):
    dist, dist_user = distributor
    customer, customer_user = dealer
    product, _ = priced_stock(app, client, maker, dist)
    pending = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    assert customer.get(f"/reviews/write/{pending['order_number']}/{product['id']}"
                        ).status_code == 404
    assert review(customer, pending, product).status_code == 404

    dist.post(f"/orders/{pending['order_number']}/reject", data={"reason": "No"})
    order = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    assert customer.get(f"/reviews/write/{order['order_number']}/{product['id']}"
                        ).status_code == 200
    response = review(customer, order, product)
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/reviews/product/{product['id']}")

    # Not a customer, or a customer who did not buy it: refused.
    assert review(dist, order, product).status_code == 403
    other, _ = second_customer(app, actions)
    assert review(other, order, product).status_code == 404
    with app.app_context():
        rows = db.query_all("SELECT * FROM product_reviews")
    assert len(rows) == 1 and rows[0]["customer_id"] == customer_user["id"]
    # The manufacturer and the dealer hear about the new review.
    assert "New 5-star review" in titles(app, maker["id"])
    assert "New 5-star review" in titles(app, dist_user["id"])


def test_one_review_per_purchase_edits_instead_of_duplicating(app, client, maker,
                                                              distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    review(customer, order, product, "3", "Average.")
    html = page(customer, f"/orders/{order['order_number']}")
    assert "Edit your review" in html
    response = review(customer, order, product, "4", "Better after a second coat.")
    assert "Your review has been updated." in flashes(customer, response)
    with app.app_context():
        rows = db.query_all("SELECT rating, review_text FROM product_reviews")
        assert rows == [{"rating": 4, "review_text": "Better after a second coat."}]
        order_id = db.query_one("SELECT id FROM orders WHERE order_number = %s",
                                (order["order_number"],))["id"]
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute("INSERT INTO product_reviews (product_id, order_id, customer_id, "
                       "rating) VALUES (%s, %s, %s, 5)",
                       (product["id"], order_id, customer_user["id"]))


def test_average_rating_and_count_shown_to_every_role(app, client, maker, distributor,
                                                      dealer, actions):
    dist, dist_user = distributor
    customer, _ = dealer
    other, _ = second_customer(app, actions)
    product, _ = priced_stock(app, client, maker, dist)
    first = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    second = delivered_customer_order(app, dist, other, dist_user, product, packs=1)
    review(customer, first, product, "5")
    review(other, second, product, "4", "Good finish.")

    html = page(customer, f"/reviews/product/{product['id']}")
    assert "4.5/5" in html and "Total Reviews:</strong> 2" in html and "Good finish." in html
    assert "4.5/5" in page(customer, f"/dealer/products/{product['id']}")
    assert "4.5/5 (2)" in page(customer, "/dealer/products")
    assert "4.5/5 (2)" in page(dist, "/distributor/inventory")
    assert "4.5/5 (2)" in page(client, "/manufacturer/products")
    assert "4.5/5" in page(client, f"/manufacturer/products/{product['id']}")
    assert "Good finish." in page(client, f"/reviews/product/{product['id']}")


@pytest.mark.parametrize("rating, text, problem", [
    ("0", "", "Choose a rating from 1 to 5 stars."),
    ("6", "", "Choose a rating from 1 to 5 stars."),
    ("abc", "", "Choose a rating from 1 to 5 stars."),
    ("", "Nice", "Choose a rating from 1 to 5 stars."),
    ("5", "x" * 1001, "Keep the review to 1000 characters."),
])
def test_review_validation(app, client, maker, distributor, dealer, rating, text, problem):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    response = review(customer, order, product, rating, text)
    assert response.status_code == 400 and problem in response.get_data(as_text=True)
    with app.app_context():
        assert db.query_one("SELECT COUNT(*) AS n FROM product_reviews")["n"] == 0


def test_reporting_an_inappropriate_review(app, client, maker, distributor, dealer, admin):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, packs=1)
    review(customer, order, product, "1", "Rude text")
    with app.app_context():
        review_id = db.query_one("SELECT id FROM product_reviews")["id"]
        admin_id = db.query_one("SELECT id FROM users WHERE role = 'ADMIN'")["id"]

    url = f"/reviews/{review_id}/report"
    assert "Please say why" in flashes(dist, dist.post(url, data={"reason": ""}))
    assert "reported to the administrators" in flashes(
        dist, dist.post(url, data={"reason": "Offensive language"}))
    assert "already reported" in flashes(dist, dist.post(url, data={"reason": "Again"}))
    assert "cannot report your own" in flashes(customer, customer.post(url,
                                                                    data={"reason": "x"}))
    assert "Review reported" in titles(app, admin_id)
    assert "Reported 1" in page(admin, f"/reviews/product/{product['id']}")
    assert "You reported this review." in page(dist, f"/reviews/product/{product['id']}")
    with app.app_context():
        assert db.query_one("SELECT COUNT(*) AS n FROM review_reports")["n"] == 1


# =========================================================================================
# Contact Support
# =========================================================================================
def raise_ticket(user_client, subject="Order not received", category="ORDER", **extra):
    data = {"category": category, "subject": subject,
            "description": "The order was marked delivered but nothing arrived.", **extra}
    response = user_client.post("/support/new", data=data, content_type="multipart/form-data")
    assert response.status_code == 302, response.get_data(as_text=True)[-400:]
    return response.headers["Location"].rsplit("/", 1)[1]


def test_every_role_raises_tickets_and_sees_only_its_own(app, client, maker, distributor,
                                                         dealer, admin):
    dist, _ = distributor
    customer, _ = dealer
    numbers = [raise_ticket(c, f"Issue {i}") for i, c in enumerate((client, dist, customer))]
    assert all(re.fullmatch(r"TKT-\d{5}", n) for n in numbers) and len(set(numbers)) == 3

    html = page(customer, "/support")
    assert numbers[2] in html and numbers[0] not in html and numbers[1] not in html
    assert customer.get(f"/support/{numbers[0]}").status_code == 404
    assert "Issue 2" in page(customer, f"/support/{numbers[2]}")
    assert "Contact Support" in page(client, "/dashboard/manufacturer")
    with app.app_context():
        admin_id = db.query_one("SELECT id FROM users WHERE role = 'ADMIN'")["id"]
    assert titles(app, admin_id).count("New support ticket") == 3
    assert "3 open support tickets" in page(admin, "/dashboard/admin")


def test_admin_filters_responds_and_updates_status(app, client, maker, dealer, admin):
    customer, customer_user = dealer
    order_ticket = raise_ticket(customer)
    tech_ticket = raise_ticket(client, "Login slow", "TECHNICAL")

    html = page(admin, "/admin/support?category=TECHNICAL")
    assert tech_ticket in html and order_ticket not in html
    html = page(admin, f"/admin/support?q={order_ticket}")
    assert order_ticket in html and tech_ticket not in html
    assert "Support Tickets" in page(admin, "/dashboard/admin")

    url = f"/admin/support/{order_ticket}"
    response = admin.post(url, data={"message": "We are checking with the courier.",
                                     "status": "IN_PROGRESS"})
    assert "has been updated" in flashes(admin, response)
    assert {"Support replied to your ticket", "Ticket in progress"} <= set(
        titles(app, customer_user["id"]))
    html = page(customer, f"/support/{order_ticket}")
    assert "We are checking with the courier." in html and "In Progress" in html
    assert order_ticket not in page(admin, "/admin/support?status=OPEN")
    assert order_ticket in page(admin, "/admin/support?status=IN_PROGRESS")
    assert "Write a reply or choose a new status" in flashes(
        admin, admin.post(url, data={"message": "", "status": "IN_PROGRESS"}))

    # Resolved, then the user replies: reopened. Closed: no more replies.
    admin.post(url, data={"message": "Redelivered today.", "status": "RESOLVED"})
    customer.post(f"/support/{order_ticket}", data={"message": "Still missing one can."})
    with app.app_context():
        ticket = db.query_one("SELECT status FROM support_tickets WHERE ticket_number = %s",
                              (order_ticket,))
        assert ticket["status"] == "OPEN"
    admin.post(url, data={"message": "", "status": "CLOSED"})
    response = customer.post(f"/support/{order_ticket}", data={"message": "Hello?"})
    assert "This ticket is closed" in flashes(customer, response)
    html = page(admin, url)
    for text in ("The order was marked delivered", "We are checking with the courier.",
                 "Redelivered today.", "Still missing one can.", "Status changed to"):
        assert text in html


def test_ticket_validation_and_attachments(app, client, maker, dealer, admin):
    customer, _ = dealer
    response = customer.post("/support/new", data={"category": "BOGUS", "subject": "",
                                                    "description": "short"})
    html = response.get_data(as_text=True)
    assert response.status_code == 400 and "Choose an issue category." in html
    response = customer.post("/support/new", content_type="multipart/form-data", data={
        "category": "QUERY", "subject": "Hello", "description": "A long enough question.",
        "attachment": (io.BytesIO(b"MZ not an image"), "virus.exe")})
    assert response.status_code == 400
    assert "JPEG or PNG image or a PDF" in response.get_data(as_text=True)

    number = raise_ticket(customer, attachment=(io.BytesIO(PNG), "photo.png"))
    url = f"/support/{number}/attachment"
    assert customer.get(url).data == PNG
    assert admin.get(url).data == PNG
    assert client.get(url).status_code == 404  # another user


def test_support_permissions(app, client, maker, admin):
    assert admin.get("/support").status_code == 403
    assert admin.get("/support/new").status_code == 403
    for path in ("/admin/support", "/admin/support/TKT-00001"):
        assert client.get(path).status_code == 403
    assert admin.get("/admin/support/TKT-99999").status_code == 404

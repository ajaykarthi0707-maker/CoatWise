"""Manufacturer -> Dealer -> Customer (Option A): the role names shown on
screen, the dealer's My Customers page, and the customer pages (Browse
Products, product details, Track Orders, Notifications, Reorder, invoice PDF).
Internally the roles keep their codes: DISTRIBUTOR is shown as Dealer and
DEALER as Customer, so the fixtures below keep the internal names.
Run with:  python -m pytest -v tests/test_customer_roles.py"""
import re

from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    _sign_in,
    dealer,
    delivered_to_distributor,
    distributor,
    line,
    place,
)
from tests.test_stage5_6 import flashes, order_status, page


def priced_stock(app, client, maker_user, dist, quantity=3):
    """The dealer (internal DISTRIBUTOR) holds `quantity` packs of 20 L with a price."""
    product, batch, _ = delivered_to_distributor(app, client, dist, maker_user, quantity)
    response = dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})
    assert response.status_code == 200, response.get_json()
    return product, batch


def delivered_customer_order(app, dist, customer, dist_user, product, packs=2):
    order = place(customer, dist_user["id"], [line(product, "20 L", packs)])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    customer.post(f"{url}/confirm-delivery")
    assert order_status(app, order) == "DELIVERED"
    return order


def second_customer(app, actions):
    other = app.test_client()
    return other, _sign_in(actions, "DEALER", "customer2@example.com", client=other)


# =========================================================================================
# Visible role names
# =========================================================================================
def test_screens_show_dealer_and_customer_names(app, client, maker, distributor, dealer):
    dist, _ = distributor
    customer, _ = dealer
    register = client.application.test_client().get("/register").get_data(as_text=True)
    assert "Dealer" in register and "Customer" in register and "Distributor" not in register

    html = page(dist, "/dashboard/distributor")
    assert "Dealer Dashboard" in html and "Distributor" not in html
    html = page(customer, "/dashboard/dealer")
    assert "Customer Dashboard" in html and "Distributor" not in html
    html = page(client, "/dashboard/manufacturer")
    assert "Recent orders from dealers" in html and "Distributor" not in html


def test_role_codes_and_urls_are_unchanged(app, distributor, dealer):
    _, dist_user = distributor
    _, customer_user = dealer
    roles = {r["role"] for r in [q1(app, "SELECT role FROM users WHERE id = %s", (dist_user["id"],)),
                                 q1(app, "SELECT role FROM users WHERE id = %s", (customer_user["id"],))]}
    assert roles == {"DISTRIBUTOR", "DEALER"}


# =========================================================================================
# Sidebars and dashboards
# =========================================================================================
def test_customer_sidebar_and_dashboard(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    place(customer, dist_user["id"], [line(product, "20 L", 1)])

    html = page(customer, "/dashboard/dealer")
    nav = html[html.index('class="cw-sidebar-nav"'):html.index("cw-sidebar-foot")]
    labels = re.findall(r'cw-side-label">([^<]+)<', nav)
    assert labels == ["Dashboard", "Browse Products", "My Orders", "Payments", "Returns",
                      "Track Orders",
                      "Scan QR Code", "Notifications", "My Profile", "Change Password",
                      "Contact Support", "Logout"]
    assert 'action="/logout"' in nav or "action=\"/auth/logout\"" in nav or "logout" in nav
    tiles = dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">(\d+)',
                            html))
    assert tiles == {"Total orders": "1", "Pending orders": "1", "Orders on the way": "0",
                     "Delivered": "0"}


def test_dealer_dashboard_has_my_customers(distributor):
    dist, _ = distributor
    html = page(dist, "/dashboard/distributor")
    for word in ("Available Stock", "New customer orders", "Customer orders to deliver",
                 "Orders from manufacturers", "Recent transactions", "My Customers"):
        assert word in html


# =========================================================================================
# My Customers (dealer, read-only)
# =========================================================================================
def test_my_customers_lists_only_this_dealers_customers(app, actions, client, maker,
                                                        distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    assert "No customer has ordered from you yet." in page(dist, "/distributor/customers")

    product, _ = priced_stock(app, client, maker, dist)
    delivered_customer_order(app, dist, customer, dist_user, product, 2)
    cancelled = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    customer.post(f"/orders/{cancelled['order_number']}/cancel")
    assert order_status(app, cancelled) == "CANCELLED"

    html = page(dist, "/distributor/customers")
    assert customer_user["company_name"] in html
    row = html[html.index(customer_user["company_name"]):]
    assert re.search(r'text-end">2</td>', row)        # two orders, one cancelled
    assert "10,800.00" in row                            # cancelled order not in the value
    # Read-only: no way to create, approve, deactivate or edit accounts.
    for word in ("Approve", "Deactivate", "Edit", "Add customer", "/admin/users"):
        assert word not in html[html.index("<main"):]
    # A customer cannot open it, and another dealer sees no one.
    assert customer.get("/distributor/customers").status_code == 403
    other = app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "dealer2@example.com", client=other)
    assert "No customer has ordered from you yet." in page(other, "/distributor/customers")


# =========================================================================================
# Browse Products and product details
# =========================================================================================
def test_browse_products_and_product_details(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    assert "No dealer has paint in stock right now." in page(customer, "/dealer/products")
    product, _ = priced_stock(app, client, maker, dist)

    html = page(customer, "/dealer/products")
    assert product["product_name"] in html and product["product_code"] in html
    assert dist_user["company_name"] in html and "5,400.00" in html and "3 packs" in html
    assert f"/dealer/products/{product['id']}" in html

    html = page(customer, f"/dealer/products/{product['id']}")
    for word in ("Product code", "Category", "Paint type", "Pack sizes", "Available dealers",
                 "5,400.00", dist_user["company_name"]):
        assert word in html
    assert f"/dealer/place-order?supplier_id={dist_user['id']}" in html
    assert customer.get("/dealer/products/999999").status_code == 404
    assert dist.get(f"/dealer/products/{product['id']}").status_code == 403


# =========================================================================================
# Track Orders and Notifications
# =========================================================================================
def test_tracking_and_notifications_follow_the_order(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    assert "You have no orders to track yet." in page(customer, "/dealer/track-orders")
    assert "No updates yet." in page(customer, "/dealer/notifications")

    product, _ = priced_stock(app, client, maker, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    url = f"/orders/{order['order_number']}"
    html = page(customer, "/dealer/track-orders")
    assert order["order_number"] in html and "Pending" in html

    dist.post(f"{url}/accept")
    html = page(customer, "/dealer/track-orders")
    assert "Confirmed" in html
    assert "Order confirmed" in page(customer, "/dealer/notifications")

    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    customer.post(f"{url}/confirm-delivery")
    html = page(customer, "/dealer/notifications")
    assert "Order dispatched" in html and "Order delivered" in html
    assert html.index("Order delivered") < html.index("Order confirmed")  # newest first


# =========================================================================================
# Reorder
# =========================================================================================
def test_reorder_creates_a_new_order_and_keeps_the_old_one(app, client, maker, distributor,
                                                           dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist, quantity=3)
    first = delivered_customer_order(app, dist, customer, dist_user, product, 2)
    old = q1(app, "SELECT * FROM orders WHERE id = %s", (first["id"],))

    response = customer.get(f"/orders/{first['order_number']}/reorder")
    assert response.status_code == 302
    assert f"reorder={first['order_number']}" in response.headers["Location"]

    # Only 1 pack is free now (2 of 3 were sold), so 1 is filled in and the customer is told.
    html = page(customer, f"/dealer/place-order?reorder={first['order_number']}")
    assert f"Reorder of {first['order_number']}" in html
    assert re.search(r'name="quantity"[^>]*\s+value="1"', html)
    assert "only 1 pack(s) available now" in html

    response = customer.post("/dealer/place-order", data={
        "supplier_id": dist_user["id"], "product_id": product["id"], "pack_size": "20 L",
        "quantity": "1"})
    assert response.status_code == 302
    rows = q1(app, "SELECT COUNT(*) AS n FROM orders WHERE buyer_id = %s",
              (first["buyer_id"] if "buyer_id" in first else old["buyer_id"],))
    assert rows["n"] == 2
    assert q1(app, "SELECT * FROM orders WHERE id = %s", (first["id"],)) == old


def test_reorder_says_so_when_nothing_is_in_stock(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist, quantity=2)
    first = delivered_customer_order(app, dist, customer, dist_user, product, 2)

    response = customer.get(f"/orders/{first['order_number']}/reorder")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/orders/{first['order_number']}")
    assert "not available" in flashes(customer).lower() or "in stock" in flashes(customer).lower()
    assert q1(app, "SELECT COUNT(*) AS n FROM orders WHERE buyer_id = %s",
              (q1(app, "SELECT buyer_id FROM orders WHERE id = %s",
                  (first["id"],))["buyer_id"],))["n"] == 1


# =========================================================================================
# Invoice PDF
# =========================================================================================
def test_invoice_pdf_only_for_the_customer_who_ordered(app, actions, client, maker,
                                                       distributor, dealer):
    dist, dist_user = distributor
    customer, customer_user = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, 2)
    url = f"/orders/{order['order_number']}/invoice.pdf"

    response = customer.get(url)
    assert response.status_code == 200 and response.mimetype == "application/pdf"
    body = response.get_data()
    assert body.startswith(b"%PDF")
    invoice = "INV-" + order["order_number"].split("-", 1)[1]
    assert invoice.encode() in body and order["order_number"].encode() in body
    assert product["product_code"].encode() in body and b"10,800.00" in body
    assert customer_user["company_name"].encode() in body
    assert dist_user["company_name"].encode() in body
    assert invoice in response.headers["Content-Disposition"]

    other, _ = second_customer(app, actions)
    assert other.get(url).status_code == 404
    assert dist.get(url).status_code == 403
    assert client.get(url).status_code == 403


def test_no_invoice_for_a_cancelled_order(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = priced_stock(app, client, maker, dist)
    order = place(customer, dist_user["id"], [line(product, "20 L", 1)])
    customer.post(f"/orders/{order['order_number']}/cancel")
    response = customer.get(f"/orders/{order['order_number']}/invoice.pdf")
    assert response.status_code == 302
    html = page(customer, f"/orders/{order['order_number']}")
    assert "Download invoice" not in html


# =========================================================================================
# Profile
# =========================================================================================
def test_customer_profile_update_keeps_role_and_status(app, dealer):
    customer, customer_user = dealer
    before = q1(app, "SELECT role, account_status FROM users WHERE id = %s",
                (customer_user["id"],))
    response = customer.post("/profile/edit", data={
        "full_name": "Renamed Customer", "phone": "9876543210",
        "role": "ADMIN", "account_status": "INACTIVE"})
    assert response.status_code in (200, 302)
    after = q1(app, "SELECT full_name, role, account_status FROM users WHERE id = %s",
               (customer_user["id"],))
    assert (after["role"], after["account_status"]) == (before["role"], before["account_status"])

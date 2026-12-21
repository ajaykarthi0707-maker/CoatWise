"""Phase 2 functional tests - role dashboards, admin user management, user
profiles and access control. Run with:  python -m pytest -v"""
import re

import pytest
from werkzeug.security import check_password_hash

from database import db
from modules.user_management import role_counts, status_counts
from tests.conftest import ADMIN_EMAIL, PASSWORD

BUSINESS_ROLES = ["MANUFACTURER", "DISTRIBUTOR", "DEALER"]
DASHBOARDS = {
    "MANUFACTURER": "/dashboard/manufacturer",
    "DISTRIBUTOR": "/dashboard/distributor",
    "DEALER": "/dashboard/dealer",
    "ADMIN": "/dashboard/admin",
}
# Phase 2 placeholder pages for modules that were never built. The
# simplification removed them, so they no longer exist for anyone.
REMOVED_PLACEHOLDERS = [
    "/manufacturer/distributors",
    "/distributor/manufacturers", "/distributor/dealers", "/distributor/payments",
    "/dealer/inventory",
]
# The pages of each role's modules (Phases 3-7). Every one stays reachable;
# combined modules (e.g. Orders & Dispatch) list their second page as a sub-link.
MANUFACTURER_MODULES = {
    "/manufacturer/products": "Paint Products",
    "/manufacturer/formulations": "Formulations",
    "/manufacturer/raw-materials": "Raw Materials",
    "/manufacturer/production": "Production",
    "/manufacturer/inventory/raw-materials": "Inventory",  # /manufacturer/inventory opens it
    "/manufacturer/costs": "Costs",
    "/manufacturer/quality-control": "Quality Control",
    "/manufacturer/operating-expenses/labour": "Operating Expenses",
    "/manufacturer/operating-expenses/history": "Expense History",
    "/manufacturer/passports": "QR Paint Passport",
    "/manufacturer/orders": "Orders &amp; Dispatch",
    "/manufacturer/dispatches": "Dispatches",
}
# Shown on screen: DISTRIBUTOR is the Dealer and DEALER the Customer.
ROLE_NAMES = {"MANUFACTURER": "Manufacturer", "DISTRIBUTOR": "Dealer", "DEALER": "Customer",
              "ADMIN": "Admin"}
ROLE_MODULES = {
    "MANUFACTURER": MANUFACTURER_MODULES,
    "DISTRIBUTOR": {
        "/distributor/inventory": "Available Stock",
        "/distributor/orders": "Orders",
        "/distributor/deliveries": "Dispatches",
        "/distributor/customers": "My Customers",
        "/distributor/paint-passport": "QR Scanner",
    },
    "DEALER": {
        "/dealer/products": "Browse Products",
        "/dealer/order-history": "My Orders",
        "/dealer/track-orders": "Track Orders",
        "/dealer/paint-passport": "Scan QR Code",
        "/dealer/notifications": "Notifications",
    },
}
# Pages shared by the three business roles (each sees only their own records there).
SHARED_PAGES = ["/payments", "/returns"]
# The simplified dashboards: the module buttons (title -> link) and the four
# key figures of each business role.
DASHBOARD_MODULES = {
    "MANUFACTURER": {
        "Raw Materials": "/manufacturer/raw-materials",
        "Formulations": "/manufacturer/formulations",
        "Production &amp; Cost": "/manufacturer/production",
        "Quality Control": "/manufacturer/quality-control",
        "Packaging": "/manufacturer/packaging",
        "Inventory": "/manufacturer/inventory",
        "QR Paint Passport": "/manufacturer/passports",
        "Orders &amp; Dispatch": "/manufacturer/orders",
        "Operating Expenses": "/manufacturer/operating-expenses/labour",
        "Profit &amp; Loss": "/manufacturer/profit",
        "Reports": "/reports",
    },
    "DISTRIBUTOR": {
        "Available Stock": "/distributor/inventory",
        "Inventory": "/distributor/stock-inventory",
        "Orders": "/distributor/orders",
        "Dispatches": "/distributor/deliveries",
        "Payments": "/payments",
        "Returns": "/returns",
        "My Customers": "/distributor/customers",
        "QR Scanner": "/distributor/paint-passport",
        "Reports": "/reports",
    },
    "DEALER": {
        "Browse Products": "/dealer/products",
        "My Orders": "/dealer/order-history",
        "Payments": "/payments",
        "Returns": "/returns",
        "Track Orders": "/dealer/track-orders",
        "Scan QR Code": "/dealer/paint-passport",
        "Notifications": "/dealer/notifications",
    },
}
STATS = {
    "MANUFACTURER": ["Finished paint stock", "Batches in progress",
                     "Orders awaiting decision", "Low-stock materials"],
    "DISTRIBUTOR": ["Available stock", "New customer orders", "Customer orders to deliver",
                    "Orders from manufacturers"],
    # The customer (internal DEALER) dashboard: its own orders.
    "DEALER": ["Total orders", "Pending orders", "Orders on the way", "Delivered"],
}
PROFILE_PAGES = ["/profile", "/profile/edit", "/profile/password"]


def _email(role):
    return f"{role.lower()}@example.com"


def _login_as(actions, role):
    """Create an approved user (or the admin) and sign in. Returns the e-mail."""
    if role == "ADMIN":
        actions.create_admin()
        email = ADMIN_EMAIL
    else:
        email = _email(role)
        actions.approved_user(role, email)
    assert actions.login(email, role).status_code == 302
    return email


def _activity(app, email):
    with app.app_context():
        rows = db.query_all(
            "SELECT a.action, a.detail, a.actor_id FROM activity_log a "
            "JOIN users u ON u.id = a.user_id WHERE u.email = %s ORDER BY a.id",
            (email,),
        )
    return rows


# --- Modules 2-4. Business dashboards ----------------------------------------------
def _quick_cards(html):
    """(title, href) of the dashboard's module buttons, in order."""
    return re.findall(r'<a class="cw-quick" href="([^"]+)">.*?cw-quick-title">([^<]+)<',
                      html, re.S)


def _sidebar_modules(html):
    nav = html.split('aria-label="Main"')[1].split("</nav>")[0]
    group = nav.split(">Modules<")[1].split("cw-sidebar-heading")[0]
    return re.findall(r'cw-side-label">([^<]+)<', group)


@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_business_dashboard_content(actions, client, role):
    _login_as(actions, role)
    page = client.get(DASHBOARDS[role])
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "Welcome, ABC Paint Industries!" in html

    # Exactly four key figures, all zero on an empty database.
    labels = re.findall(r'cw-tile-label">([^<]+)<', html)
    assert labels == STATS[role]
    assert html.count('<span class="cw-tile-value">0</span>') == 4

    # One button per module, in the approved order, and the same list in the sidebar.
    expected = DASHBOARD_MODULES[role]
    assert [(t, h) for h, t in _quick_cards(html)] == list(expected.items())
    assert _sidebar_modules(html) == list(expected)

    # The crowded Phase 2 panels are gone.
    for removed in ("Coming soon", "Not connected yet", "Recent activity",
                    "profile &amp; company", "Account status", "<canvas", "chart.umd"):
        assert removed not in html, removed


def test_manufacturer_dashboard_shows_a_low_stock_alert_only_when_needed(actions, app, client):
    _login_as(actions, "MANUFACTURER")
    html = client.get("/dashboard/manufacturer").get_data(as_text=True)
    assert "Low stock:" not in html

    with app.app_context():
        maker = db.query_one("SELECT id FROM users WHERE email = %s",
                             (_email("MANUFACTURER"),))["id"]
        db.execute(
            "INSERT INTO raw_materials (manufacturer_id, material_code, material_name, "
            "category, unit, supplier_name, current_stock, minimum_stock, unit_price, status) "
            "VALUES (%s, 'TIO2', 'Titanium Dioxide', 'PIGMENT', 'kg', 'Acme', 2, 10, 100, "
            "'ACTIVE')", (maker,))
    html = client.get("/dashboard/manufacturer").get_data(as_text=True)
    alert = html.split("Low stock:")[1].split("</div>")[0]
    assert "Titanium Dioxide" in alert and "2 / min 10 kg" in alert
    assert 'href="/manufacturer/raw-materials?stock=low"' in alert
    figures = dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">([^<]+)<',
                              html))
    assert figures["Low-stock materials"] == "1"


def test_dealer_dashboard_has_no_profile_card_but_the_sidebar_links_the_profile(actions, client):
    _login_as(actions, "DEALER")
    html = client.get("/dashboard/dealer").get_data(as_text=True)
    assert "Profile Management" not in html
    assert 'href="/profile"' in html
    assert client.get("/dealer/profile").status_code == 404


@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_removed_placeholder_sections_no_longer_exist(actions, client, role):
    _login_as(actions, role)
    html = client.get(DASHBOARDS[role]).get_data(as_text=True)
    for path in REMOVED_PLACEHOLDERS:
        assert client.get(path).status_code == 404, path
        assert f'href="{path}"' not in html, path


@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_combined_modules_show_their_pages_as_sub_links(actions, client, role):
    _login_as(actions, role)
    combined = {
        "MANUFACTURER": {
            "/manufacturer/products": ("Formulations", ["Formulations", "Paint Products"]),
            "/manufacturer/costs": ("Production &amp; Cost", ["Batches", "Production Costs"]),
            "/manufacturer/dispatches": ("Orders &amp; Dispatch",
                                         ["Orders", "Dispatches", "Dealer Receivables",
                                          "Returns"]),
            "/manufacturer/operating-expenses/water": (
                "Operating Expenses", ["Labour Charges", "Electricity Charges",
                                       "Water Charges", "Expense History"]),
        },
    }.get(role, {})
    for path, (module, subs) in combined.items():
        html = client.get(path).get_data(as_text=True)
        active = re.findall(r'cw-side-link active"[^>]*>\s*<i[^>]*></i>\s*'
                            r'<span class="cw-side-label">([^<]+)<', html)
        assert active == [module], path
        assert re.findall(r'cw-side-sublink[^>]*>([^<]+)<', html) == subs, path
    # On the dashboard no module is open, so no sub-links are shown.
    assert "cw-side-sublink" not in client.get(DASHBOARDS[role]).get_data(as_text=True)


# --- Module 1. Admin dashboard ---------------------------------------------------------
def _populate(actions):
    """3 manufacturers, 2 distributors, 1 dealer in a mix of statuses."""
    people = [
        ("MANUFACTURER", "m1@example.com", "APPROVED", "Maya Iyer", "Sunrise Coatings"),
        ("MANUFACTURER", "m2@example.com", "PENDING", "Ravi Kumar", "Kumar Paint Works"),
        ("MANUFACTURER", "m3@example.com", "REJECTED", "Nina Shah", "Shah Pigments"),
        ("DISTRIBUTOR", "d1@example.com", "APPROVED", "Omar Khan", "Khan Distribution"),
        ("DISTRIBUTOR", "d2@example.com", "INACTIVE", "Lata Nair", "Nair Supply Co"),
        ("DEALER", "s1@example.com", "PENDING", "Tara Bose", "Bose Colour Shop"),
    ]
    for role, email, status, name, company in people:
        actions.register(role=role, email=email, full_name=name, company_name=company)
        actions.set_status(email, status)


def test_admin_dashboard_statistics(actions, app, client):
    _populate(actions)
    _login_as(actions, "ADMIN")

    with app.app_context():
        assert status_counts() == {
            "PENDING": 2, "APPROVED": 2, "REJECTED": 1, "INACTIVE": 1, "TOTAL": 6,
        }
        assert role_counts() == {"MANUFACTURER": 3, "DISTRIBUTOR": 2, "DEALER": 1}

    html = client.get("/dashboard/admin").get_data(as_text=True)
    figures = dict(re.findall(r'cw-tile-label">([^<]+)</span>\s*<span class="cw-tile-value">([^<]+)<',
                              html))
    assert figures == {"Pending approvals": "2", "Active users": "2", "Orders": "0",
                       "Completed batches": "0"}
    assert "6 registered in total" in html

    # Pending requests list shows only pending users, with decision buttons.
    pending = html.split("Pending approval requests")[1].split("</section>")[0]
    assert "Ravi Kumar" in pending and "Tara Bose" in pending
    assert "Maya Iyer" not in pending
    assert "Approve" in pending and "Reject" in pending

    # Buttons for the admin's three modules; the old charts and lists are gone.
    assert [(t, h) for h, t in _quick_cards(html)] == [
        ("User Management", "/admin/users"), ("Reports &amp; Analytics", "/reports"),
        ("Reset Business Data", "/admin/reset-data"),
    ]
    for removed in ("<canvas", "Recent registrations", "Recent account activity"):
        assert removed not in html, removed

    # Notification bell and the User Management badge report the pending requests.
    assert "2 registrations awaiting approval" in html
    users_link = html.split('href="/admin/users"')[1].split("</a>")[0]
    assert '<span class="cw-side-badge">2</span>' in users_link


def test_admin_sidebar_lists_only_the_kept_admin_modules(actions, client):
    _login_as(actions, "ADMIN")
    html = client.get("/dashboard/admin").get_data(as_text=True)
    nav = html.split('aria-label="Main"')[1].split("</nav>")[0]
    assert re.findall(r'cw-side-label">([^<]+)<', nav) == [
        "Dashboard", "User Management", "Reports &amp; Analytics", "Support Tickets",
        "Reset Business Data", "My Profile", "Change Password", "Logout",
    ]
    # The pages taken out of the menu still open for the admin.
    for path in ("/admin/manufacturing", "/admin/quality", "/admin/orders"):
        assert client.get(path).status_code == 200, path


def test_admin_dashboard_without_users_shows_no_charts(actions, client):
    _login_as(actions, "ADMIN")
    html = client.get("/dashboard/admin").get_data(as_text=True)
    assert "No registrations are waiting for approval." in html
    assert "No new notifications." in html
    assert "chart.umd" not in html and "<canvas" not in html


def test_admin_can_decide_from_the_dashboard(actions, app, client):
    actions.register(role="DEALER", email="dealer@example.com")
    user_id = actions.user("dealer@example.com")["id"]
    _login_as(actions, "ADMIN")

    response = client.post(f"/admin/users/{user_id}/approve", data={"return_to": "dashboard"})
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard/admin")
    assert actions.user("dealer@example.com")["account_status"] == "APPROVED"

    html = client.get("/dashboard/admin").get_data(as_text=True)
    assert "No registrations are waiting for approval." in html
    # The decision appears in the user's history.
    detail = client.get(f"/admin/users/{user_id}").get_data(as_text=True)
    assert "Account approved by the administrator" in detail

    # The decision is recorded against the user, with the admin as the actor.
    admin_id = actions.user(ADMIN_EMAIL)["id"]
    assert [(r["action"], r["actor_id"]) for r in _activity(app, "dealer@example.com")] == [
        ("APPROVED", admin_id)
    ]


# --- Module 1. Search and filtering --------------------------------------------------------
def _listed(client, **query):
    page = client.get("/admin/users", query_string=query)
    assert page.status_code == 200
    table = page.get_data(as_text=True).split("<table", 1)
    body = table[1] if len(table) > 1 else ""
    emails = ["m1", "m2", "m3", "d1", "d2", "s1"]
    return {e for e in emails if f"{e}@example.com" in body}


def test_admin_search_and_filters(actions, client):
    _populate(actions)
    _login_as(actions, "ADMIN")

    assert _listed(client) == {"m1", "m2", "m3", "d1", "d2", "s1"}
    assert _listed(client, q="maya") == {"m1"}                  # name
    assert _listed(client, q="D1@EXAMPLE") == {"d1"}            # email, any case
    assert _listed(client, q="Pigments") == {"m3"}              # company
    assert _listed(client, q="dealer") == {"s1"}                # role
    assert _listed(client, q="no such user") == set()

    assert _listed(client, status="PENDING") == {"m2", "s1"}
    assert _listed(client, status="APPROVED") == {"m1", "d1"}
    assert _listed(client, status="REJECTED") == {"m3"}
    assert _listed(client, status="INACTIVE") == {"d2"}
    assert _listed(client, role="DISTRIBUTOR") == {"d1", "d2"}
    assert _listed(client, role="MANUFACTURER", status="PENDING") == {"m2"}
    assert _listed(client, q="kumar", status="APPROVED") == set()

    # Unknown filter values are ignored rather than trusted.
    assert _listed(client, status="BOGUS", role="ADMIN") == {"m1", "m2", "m3", "d1", "d2", "s1"}
    # Wildcards and quotes are plain text, not SQL.
    assert _listed(client, q="%") == set()
    assert _listed(client, q="_") == set()
    assert _listed(client, q="' OR '1'='1") == set()


def test_admin_action_returns_to_the_filtered_list(actions, client):
    _populate(actions)
    _login_as(actions, "ADMIN")
    user_id = actions.user("m2@example.com")["id"]

    response = client.post(
        f"/admin/users/{user_id}/approve",
        data={"return_status": "PENDING", "return_role": "MANUFACTURER", "return_q": "kumar"},
    )
    location = response.headers["Location"]
    assert "status=PENDING" in location and "role=MANUFACTURER" in location and "q=kumar" in location


def test_admin_user_detail_shows_details_and_history(actions, client):
    _populate(actions)
    _login_as(actions, "ADMIN")
    user_id = actions.user("d1@example.com")["id"]

    client.post(f"/admin/users/{user_id}/deactivate", data={"return_to": "detail"})
    html = client.get(f"/admin/users/{user_id}").get_data(as_text=True)
    for text in (
        "Omar Khan", "Khan Distribution", "d1@example.com", "INACTIVE",
        "Account deactivated by the administrator", "Account registered", "Activate",
    ):
        assert text in html, text


# --- Module 1 / 9. Activation and deactivation ------------------------------------------------
def test_deactivation_blocks_access_and_activation_restores_it(actions, app, client):
    actions.create_admin()
    email = "dealer@example.com"
    user_id = actions.approved_user("DEALER", email)["id"]

    dealer = app.test_client()
    assert actions.login(email, "DEALER", client=dealer).status_code == 302
    assert dealer.get("/dashboard/dealer").status_code == 200

    actions.login(ADMIN_EMAIL, "ADMIN")
    client.post(f"/admin/users/{user_id}/deactivate")
    assert actions.user(email)["account_status"] == "INACTIVE"

    # The open session ends at once, and signing in again is refused.
    for path in ["/dashboard/dealer", "/dealer/products"] + PROFILE_PAGES:
        response = dealer.get(path)
        assert response.status_code == 302 and "/login" in response.headers["Location"], path
    refused = actions.login(email, "DEALER", client=dealer)
    assert b"Your account has been deactivated." in refused.data

    client.post(f"/admin/users/{user_id}/activate")
    assert actions.user(email)["account_status"] == "APPROVED"
    returning = app.test_client()
    assert actions.login(email, "DEALER", client=returning).status_code == 302
    assert returning.get("/dashboard/dealer").status_code == 200

    actions_logged = [r["action"] for r in _activity(app, email)]
    assert actions_logged == ["LOGIN", "DEACTIVATED", "ACTIVATED", "LOGIN"]


def test_role_change_is_recorded(actions, app, client):
    user_id = actions.approved_user("DEALER", "dealer@example.com")["id"]
    _login_as(actions, "ADMIN")
    client.post(f"/admin/users/{user_id}/role", data={"role": "DISTRIBUTOR"})
    client.post(f"/admin/users/{user_id}/role", data={"role": "DISTRIBUTOR"})  # no change

    rows = _activity(app, "dealer@example.com")
    assert [(r["action"], r["detail"]) for r in rows] == [
        ("ROLE_CHANGED", "Customer to Dealer")
    ]


# --- Module 7. Access control ------------------------------------------------------------------
ALL_SECTION_PATHS = [path for paths in ROLE_MODULES.values() for path in paths] + SHARED_PAGES
ADMIN_PAGES = ["/admin/users", "/admin/users?q=a&role=DEALER", "/admin/users/1"]


@pytest.mark.parametrize(
    "path", list(DASHBOARDS.values()) + ALL_SECTION_PATHS + ADMIN_PAGES + PROFILE_PAGES
)
def test_anonymous_visitor_is_redirected_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


@pytest.mark.parametrize("path", ["/profile/edit", "/profile/password"])
def test_anonymous_visitor_cannot_post_profile_forms(client, path):
    response = client.post(path, data={"full_name": "X", "phone": "9876543210"})
    assert response.status_code == 302 and "/login" in response.headers["Location"]


@pytest.mark.parametrize("role", BUSINESS_ROLES + ["ADMIN"])
def test_each_role_reaches_only_its_own_pages(actions, client, role):
    _login_as(actions, role)

    for other, path in DASHBOARDS.items():
        assert client.get(path).status_code == (200 if other == role else 403), path
    for path in REMOVED_PLACEHOLDERS:
        assert client.get(path).status_code == 404, path
    for owner, paths in ROLE_MODULES.items():
        for path in paths:
            assert client.get(path).status_code == (200 if owner == role else 403), path
    for path in SHARED_PAGES:
        assert client.get(path).status_code == (403 if role == "ADMIN" else 200), path

    admin_status = 200 if role == "ADMIN" else 403
    assert client.get("/admin/users").status_code == admin_status
    assert client.get("/admin/users?status=PENDING&q=x").status_code == admin_status
    if role != "ADMIN":
        assert client.get("/admin/users/1").status_code == 403
        for action in ("approve", "reject", "activate", "deactivate"):
            assert client.post(f"/admin/users/1/{action}").status_code == 403

    # Everyone has their own profile pages.
    for path in PROFILE_PAGES:
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_navigation_lists_only_the_users_own_role(actions, client, role):
    _login_as(actions, role)
    html = client.get(DASHBOARDS[role]).get_data(as_text=True)
    assert "/admin/users" not in html
    for other, paths in ROLE_MODULES.items():
        if other != role:
            prefix = next(iter(paths)).rsplit("/", 1)[0]
            assert f'href="{prefix}/' not in html, prefix


@pytest.mark.parametrize("status", ["PENDING", "REJECTED", "INACTIVE"])
def test_non_approved_accounts_cannot_use_protected_pages(actions, client, status):
    email = "maker@example.com"
    actions.approved_user("MANUFACTURER", email)
    actions.login(email, "MANUFACTURER")
    assert client.get("/dashboard/manufacturer").status_code == 200

    actions.set_status(email, status)
    protected = ["/dashboard", "/dashboard/manufacturer", "/manufacturer/products"] + PROFILE_PAGES
    for path in protected:
        response = client.get(path)
        assert response.status_code == 302 and "/login" in response.headers["Location"], path

    # Neither form can be used to change anything while the account is blocked.
    client.post("/profile/edit", data={"full_name": "Changed", "phone": "9876543210"})
    client.post(
        "/profile/password",
        data={"current_password": PASSWORD, "password": "NewPaint999", "confirm_password": "NewPaint999"},
    )
    user = actions.user(email)
    assert user["full_name"] == "Asha Rao"
    assert check_password_hash(user["password_hash"], PASSWORD)

    assert actions.login(email, "MANUFACTURER").status_code == 401


# --- Module 5. Profile --------------------------------------------------------------------------
@pytest.mark.parametrize("role", BUSINESS_ROLES + ["ADMIN"])
def test_profile_page_shows_account_details(actions, client, role):
    email = _login_as(actions, role)
    user = actions.user(email)
    html = client.get("/profile").get_data(as_text=True)

    for text in (
        user["full_name"], email, user["phone"], user["company_name"],
        user["company_address"], ROLE_NAMES[role], "APPROVED", "Registered On",
        user["created_at"].strftime("%d %b %Y"),
    ):
        assert text in html, text
    assert user["password_hash"] not in html


def test_profile_update(actions, app, client):
    email = _login_as(actions, "DISTRIBUTOR")
    response = client.post(
        "/profile/edit",
        data={"full_name": "  Asha R. Menon ", "phone": "+91 91234 56789"},
        follow_redirects=True,
    )
    assert b"Your profile has been updated." in response.data
    assert b"Asha R. Menon" in response.data

    user = actions.user(email)
    assert user["full_name"] == "Asha R. Menon"
    assert user["phone"] == "+919123456789"
    assert [r["action"] for r in _activity(app, email)] == ["LOGIN", "PROFILE_UPDATED"]
    # Still signed in afterwards.
    assert client.get("/dashboard/distributor").status_code == 200


def test_profile_update_cannot_change_protected_fields(actions, client):
    email = _login_as(actions, "DEALER")
    before = actions.user(email)

    client.post(
        "/profile/edit",
        data={
            "full_name": "Asha Rao", "phone": "9876500000",
            "role": "ADMIN", "account_status": "INACTIVE", "email": "other@example.com",
            "company_name": "Hijacked Ltd", "company_address": "Elsewhere",
            "id": "999", "password_hash": "x",
        },
    )
    after = actions.user(email)
    assert after["phone"] == "9876500000"
    for field in ("id", "email", "role", "account_status", "company_name",
                  "company_address", "password_hash", "created_at"):
        assert after[field] == before[field], field
    assert client.get("/dashboard/admin").status_code == 403


@pytest.mark.parametrize(
    "data, message",
    [
        ({"full_name": "  ", "phone": "9876543210"}, b"Full name is required."),
        ({"full_name": "A" * 121, "phone": "9876543210"}, b"Full name must be at most 120 characters."),
        ({"full_name": "Asha Rao", "phone": ""}, b"Phone number is required."),
        ({"full_name": "Asha Rao", "phone": "12345"}, b"Please enter a valid phone number"),
    ],
)
def test_profile_update_validation(actions, client, data, message):
    email = _login_as(actions, "DEALER")
    response = client.post("/profile/edit", data=data)
    assert response.status_code == 400
    assert message in response.data
    user = actions.user(email)
    assert (user["full_name"], user["phone"]) == ("Asha Rao", "+919876543210")


def test_users_edit_only_their_own_profile(actions, app, client):
    actions.approved_user("DEALER", "other@example.com")
    _login_as(actions, "MANUFACTURER")
    other_id = actions.user("other@example.com")["id"]

    client.post(
        "/profile/edit",
        data={"full_name": "Mine Only", "phone": "9876543210", "user_id": other_id, "id": other_id},
    )
    assert actions.user("other@example.com")["full_name"] == "Asha Rao"
    assert actions.user(_email("MANUFACTURER"))["full_name"] == "Mine Only"


def test_change_password(actions, app, client):
    email = _login_as(actions, "MANUFACTURER")
    other_device = app.test_client()
    assert actions.login(email, "MANUFACTURER", client=other_device).status_code == 302

    response = client.post(
        "/profile/password",
        data={"current_password": PASSWORD, "password": "NewPaint999", "confirm_password": "NewPaint999"},
        follow_redirects=True,
    )
    assert b"Your password has been changed." in response.data
    stored = actions.user(email)["password_hash"]
    assert stored != "NewPaint999" and check_password_hash(stored, "NewPaint999")

    # This browser stays signed in; every other session is closed.
    assert client.get("/dashboard/manufacturer").status_code == 200
    assert other_device.get("/dashboard/manufacturer").status_code == 302

    fresh = app.test_client()
    assert actions.login(email, "MANUFACTURER", client=fresh).status_code == 401
    assert actions.login(email, "MANUFACTURER", password="NewPaint999", client=fresh).status_code == 302
    assert "PASSWORD_CHANGED" in [r["action"] for r in _activity(app, email)]


@pytest.mark.parametrize(
    "data, message",
    [
        ({"current_password": "WrongPass1", "password": "NewPaint999", "confirm_password": "NewPaint999"},
         b"Your current password is incorrect."),
        ({"current_password": PASSWORD, "password": "NewPaint999", "confirm_password": "Other999999"},
         b"Password and confirm password do not match."),
        ({"current_password": PASSWORD, "password": "short1", "confirm_password": "short1"},
         b"Password must be at least 8 characters long."),
        ({"current_password": PASSWORD, "password": "onlyletters", "confirm_password": "onlyletters"},
         b"at least one letter and one number"),
        ({"current_password": PASSWORD, "password": PASSWORD, "confirm_password": PASSWORD},
         b"must be different from the current one"),
        ({}, b"Your current password is incorrect."),
    ],
)
def test_change_password_validation(actions, client, data, message):
    email = _login_as(actions, "DEALER")
    response = client.post("/profile/password", data=data)
    assert response.status_code == 400
    assert message in response.data
    assert check_password_hash(actions.user(email)["password_hash"], PASSWORD)
    assert client.get("/dashboard/dealer").status_code == 200


# --- Module 6. Layout and security headers ---------------------------------------------------------
@pytest.mark.parametrize("role", BUSINESS_ROLES + ["ADMIN"])
def test_shared_layout_on_every_role(actions, client, role):
    _login_as(actions, role)
    for path in (DASHBOARDS[role], "/profile"):
        page = client.get(path)
        html = page.get_data(as_text=True)
        for text in (
            'id="cwSidebar"', "cw-topbar", "Notifications", "My Profile",
            "Change Password", "Logout", f"{ROLE_NAMES[role]} workspace",
        ):
            assert text in html, (path, text)
        # The Content-Security-Policy allows no inline styles or scripts.
        assert ' style="' not in html and "<script>" not in html, path
        assert page.headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]


def test_new_forms_require_a_csrf_token(actions, app):
    from app import create_app
    from tests.conftest import TEST_DB_NAME

    actions.approved_user("DEALER", "dealer@example.com")
    strict = create_app({"TESTING": True, "SECRET_KEY": "test", "DB_NAME": TEST_DB_NAME})
    client = strict.test_client()

    def token(path):
        page = client.get(path)
        return re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()

    signed_in = client.post(
        "/login",
        data={"email": "dealer@example.com", "password": PASSWORD, "role": "DEALER",
              "csrf_token": token("/login")},
    )
    assert signed_in.status_code == 302
    assert client.get("/profile").status_code == 200

    # Without a token both forms are refused and nothing changes.
    client.post("/profile/edit", data={"full_name": "No Token", "phone": "9876543210"})
    client.post(
        "/profile/password",
        data={"current_password": PASSWORD, "password": "NewPaint999", "confirm_password": "NewPaint999"},
    )
    user = actions.user("dealer@example.com")
    assert user["full_name"] == "Asha Rao"
    assert check_password_hash(user["password_hash"], PASSWORD)

    # With the page's token the same request is accepted.
    client.post(
        "/profile/edit",
        data={"full_name": "With Token", "phone": "9876543210", "csrf_token": token("/profile/edit")},
    )
    assert actions.user("dealer@example.com")["full_name"] == "With Token"

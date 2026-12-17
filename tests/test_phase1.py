"""Phase 1 functional tests - the 18 scenarios from the specification, plus
extra security checks. Run with:  python -m pytest -v"""
import re

import pytest
from werkzeug.security import check_password_hash

from app import create_app
from tests.conftest import ADMIN_EMAIL, PASSWORD, TEST_DB_NAME

SUCCESS = b"Your registration has been submitted successfully. Please wait for administrator approval."
INVALID = b"Invalid email address or password."
ROLE_MISMATCH = b"Selected role does not match your account."
PENDING = b"Your account is awaiting administrator approval."

DASHBOARDS = {
    "MANUFACTURER": "/dashboard/manufacturer",
    "DISTRIBUTOR": "/dashboard/distributor",
    "DEALER": "/dashboard/dealer",
    "ADMIN": "/dashboard/admin",
}
BUSINESS_ROLES = ["MANUFACTURER", "DISTRIBUTOR", "DEALER"]
# Shown on screen: DISTRIBUTOR is the Dealer and DEALER the Customer.
ROLE_NAMES = {"MANUFACTURER": "Manufacturer", "DISTRIBUTOR": "Dealer", "DEALER": "Customer"}


# --- 1-3. Registration ---------------------------------------------------------
@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_registration_for_each_business_role(actions, role):
    email = f"{role.lower()}@example.com"
    response = actions.register(role=role, email=email)

    assert SUCCESS in response.data
    user = actions.user(email)
    assert user["role"] == role
    assert user["account_status"] == "PENDING"
    assert user["phone"] == "+919876543210"
    # The password is stored only as a hash.
    assert user["password_hash"] != PASSWORD
    assert check_password_hash(user["password_hash"], PASSWORD)


# --- 4. Admin login ---------------------------------------------------------------
def test_admin_login(actions, client):
    actions.create_admin()
    admin = actions.user(ADMIN_EMAIL)
    assert admin["role"] == "ADMIN" and admin["account_status"] == "APPROVED"

    response = actions.login(ADMIN_EMAIL, "ADMIN")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard/admin")

    page = client.get("/dashboard/admin")
    assert page.status_code == 200
    assert b"Welcome, CoatWise!" in page.data
    assert b"Site Admin" in page.data


# --- 5-7. Business role logins -----------------------------------------------------
@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_login_redirects_to_own_dashboard(actions, client, role):
    email = f"{role.lower()}@example.com"
    actions.approved_user(role, email)

    response = actions.login(email, role)
    assert response.status_code == 302
    assert response.headers["Location"].endswith(DASHBOARDS[role])

    page = client.get(DASHBOARDS[role])
    assert page.status_code == 200
    assert b"Welcome, ABC Paint Industries!" in page.data
    assert b"Asha Rao" in page.data
    assert f"Your Role: <strong>{ROLE_NAMES[role]}</strong>.".encode() in page.data
    assert b"You have successfully logged into CoatWise." in page.data
    assert b"Logout" in page.data


def test_role_is_accepted_case_insensitively(actions):
    actions.approved_user("DEALER", "dealer@example.com")
    assert actions.login("Dealer@Example.com", "dealer").status_code == 302


# --- 8. Incorrect password -----------------------------------------------------------
def test_incorrect_password(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    response = actions.login("dealer@example.com", "DEALER", password="WrongPass1")
    assert response.status_code == 401
    assert INVALID in response.data
    assert client.get("/dashboard/dealer").status_code == 302


def test_unknown_email_gives_same_message(actions):
    response = actions.login("nobody@example.com", "DEALER")
    assert response.status_code == 401
    assert INVALID in response.data


# --- 9. Incorrect selected role --------------------------------------------------------
def test_incorrect_selected_role(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    response = actions.login("dealer@example.com", "MANUFACTURER")
    assert ROLE_MISMATCH in response.data
    assert client.get("/dashboard/manufacturer").status_code == 302
    assert client.get("/dashboard/dealer").status_code == 302


def test_business_user_cannot_log_in_as_admin(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    response = actions.login("dealer@example.com", "ADMIN")
    assert ROLE_MISMATCH in response.data
    assert client.get("/admin/users").status_code == 302


# --- 10. Duplicate e-mail ----------------------------------------------------------------
def test_duplicate_email_registration(actions, app):
    actions.register(email="maker@example.com")
    response = actions.register(email="MAKER@example.com", role="DEALER")
    assert b"An account with this email address already exists." in response.data
    assert SUCCESS not in response.data

    from database import db

    with app.app_context():
        count = db.query_one("SELECT COUNT(*) AS n FROM users")["n"]
    assert count == 1


# --- Registration validation ----------------------------------------------------------------
@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"full_name": "  "}, b"Full name is required."),
        ({"company_name": ""}, b"Company name is required."),
        ({"company_address": ""}, b"Company address is required."),
        ({"email": "not-an-email"}, b"Please enter a valid email address."),
        ({"phone": "12345"}, b"Please enter a valid phone number"),
        ({"phone": "98765abc10"}, b"Please enter a valid phone number"),
        ({"confirm_password": "Different123"}, b"Password and confirm password do not match."),
        ({"password": "short1", "confirm_password": "short1"}, b"Password must be at least 8 characters long."),
        ({"password": "onlyletters", "confirm_password": "onlyletters"}, b"at least one letter and one number"),
        ({"role": ""}, b"Please select your business role."),
        ({"role": "ADMIN"}, b"Please select a valid business role."),
        ({"role": "admin"}, b"Please select a valid business role."),
    ],
)
def test_registration_validation(actions, overrides, message):
    email = overrides.get("email", "maker@example.com")
    response = actions.register(**overrides)
    assert response.status_code == 400
    assert message in response.data
    assert actions.user(email) is None


def test_register_page_does_not_offer_admin(client):
    page = client.get("/register")
    assert b"CREATE YOUR ACCOUNT" in page.data
    assert b'value="ADMIN"' not in page.data
    assert b'value="MANUFACTURER"' in page.data


def test_login_page_content(client):
    page = client.get("/login")
    assert page.status_code == 200
    for text in (
        b"Smart Paint Manufacturing &amp; Supply Chain Management",
        b"Enter your registered email address.",
        b"Enter your password.",
        b"Select Your Role",
        b'value="ADMIN"',
        b"Remember Me",
        b"Forgot Password?",
        b"Register",
        b"Smart Manufacturing. Smarter Decisions.",
    ):
        assert text in page.data


# --- 11-12. Pending / rejected / inactive accounts ------------------------------------------
def test_pending_account_login(actions, client):
    actions.register(role="DEALER", email="dealer@example.com")
    response = actions.login("dealer@example.com", "DEALER")
    assert PENDING in response.data
    assert client.get("/dashboard/dealer").status_code == 302


def test_rejected_account_login(actions, client):
    actions.register(role="DEALER", email="dealer@example.com")
    actions.set_status("dealer@example.com", "REJECTED")
    response = actions.login("dealer@example.com", "DEALER")
    assert b"Your registration has been rejected." in response.data
    assert client.get("/dashboard/dealer").status_code == 302


def test_inactive_account_login(actions, client):
    actions.register(role="DEALER", email="dealer@example.com")
    actions.set_status("dealer@example.com", "INACTIVE")
    response = actions.login("dealer@example.com", "DEALER")
    assert b"Your account has been deactivated." in response.data
    assert client.get("/dashboard/dealer").status_code == 302


# --- 13. Unauthorized dashboard access ---------------------------------------------------------
@pytest.mark.parametrize(
    "path", list(DASHBOARDS.values()) + ["/dashboard", "/admin/users", "/admin/users/1"]
)
def test_anonymous_visitor_is_sent_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


@pytest.mark.parametrize("role", BUSINESS_ROLES)
def test_user_cannot_open_another_roles_dashboard(actions, client, role):
    email = f"{role.lower()}@example.com"
    actions.approved_user(role, email)
    actions.login(email, role)

    for other_role, path in DASHBOARDS.items():
        expected = 200 if other_role == role else 403
        assert client.get(path).status_code == expected, path
    assert client.get("/admin/users").status_code == 403
    assert client.post("/admin/users/1/approve").status_code == 403
    assert client.post("/admin/users/1/role", data={"role": "DEALER"}).status_code == 403


def test_admin_cannot_open_business_dashboards(actions, client):
    actions.create_admin()
    actions.login(ADMIN_EMAIL, "ADMIN")
    for role in BUSINESS_ROLES:
        assert client.get(DASHBOARDS[role]).status_code == 403


def test_deactivation_ends_an_active_session(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    actions.login("dealer@example.com", "DEALER")
    assert client.get("/dashboard/dealer").status_code == 200

    actions.set_status("dealer@example.com", "INACTIVE")
    assert client.get("/dashboard/dealer").status_code == 302


# --- 14-15. Admin approval / rejection, activation, roles ------------------------------------
def test_admin_approval(actions, app, client):
    actions.create_admin()
    actions.register(role="DISTRIBUTOR", email="dist@example.com")
    user_id = actions.user("dist@example.com")["id"]
    actions.login(ADMIN_EMAIL, "ADMIN")

    listing = client.get("/admin/users")
    assert listing.status_code == 200
    for text in (b"dist@example.com", b"ABC Paint Industries", b"+919876543210", b"PENDING", b"Approve", b"Reject"):
        assert text in listing.data
    assert ADMIN_EMAIL.encode() not in listing.data.split(b"<table")[1]

    detail = client.get(f"/admin/users/{user_id}")
    assert b"12 Industrial Estate, Pune" in detail.data

    response = client.post(f"/admin/users/{user_id}/approve", follow_redirects=True)
    assert b"has been approved." in response.data
    assert actions.user("dist@example.com")["account_status"] == "APPROVED"

    other = app.test_client()
    assert actions.login("dist@example.com", "DISTRIBUTOR", client=other).status_code == 302
    assert other.get("/dashboard/distributor").status_code == 200


def test_admin_rejection(actions, app, client):
    actions.create_admin()
    actions.register(role="DEALER", email="dealer@example.com")
    user_id = actions.user("dealer@example.com")["id"]
    actions.login(ADMIN_EMAIL, "ADMIN")

    response = client.post(f"/admin/users/{user_id}/reject", follow_redirects=True)
    assert b"has been rejected." in response.data
    assert actions.user("dealer@example.com")["account_status"] == "REJECTED"

    other = app.test_client()
    response = actions.login("dealer@example.com", "DEALER", client=other)
    assert b"Your registration has been rejected." in response.data


def test_admin_deactivate_and_activate(actions, client):
    actions.create_admin()
    user_id = actions.approved_user("DEALER", "dealer@example.com")["id"]
    actions.login(ADMIN_EMAIL, "ADMIN")

    client.post(f"/admin/users/{user_id}/deactivate")
    assert actions.user("dealer@example.com")["account_status"] == "INACTIVE"
    client.post(f"/admin/users/{user_id}/activate")
    assert actions.user("dealer@example.com")["account_status"] == "APPROVED"

    # An action that does not apply to the current status changes nothing.
    response = client.post(f"/admin/users/{user_id}/reject", follow_redirects=True)
    assert b"Cannot reject" in response.data
    assert actions.user("dealer@example.com")["account_status"] == "APPROVED"


def test_admin_assigns_only_business_roles(actions, client):
    actions.create_admin()
    user_id = actions.approved_user("DEALER", "dealer@example.com")["id"]
    admin_id = actions.user(ADMIN_EMAIL)["id"]
    actions.login(ADMIN_EMAIL, "ADMIN")

    client.post(f"/admin/users/{user_id}/role", data={"role": "DISTRIBUTOR"})
    assert actions.user("dealer@example.com")["role"] == "DISTRIBUTOR"

    response = client.post(
        f"/admin/users/{user_id}/role", data={"role": "ADMIN"}, follow_redirects=True
    )
    assert b"Only Manufacturer, Dealer or Customer can be assigned." in response.data
    assert actions.user("dealer@example.com")["role"] == "DISTRIBUTOR"

    # Admin accounts cannot be changed through user management.
    assert client.post(f"/admin/users/{admin_id}/deactivate").status_code == 404
    assert client.post(f"/admin/users/{admin_id}/role", data={"role": "DEALER"}).status_code == 404
    assert actions.user(ADMIN_EMAIL)["role"] == "ADMIN"
    assert actions.user(ADMIN_EMAIL)["account_status"] == "APPROVED"


# --- 16. Logout --------------------------------------------------------------------------
def test_logout(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    actions.login("dealer@example.com", "DEALER", remember="on")
    assert client.get("/dashboard/dealer").status_code == 200

    response = actions.logout()
    assert b"You have been logged out successfully." in response.data
    assert client.get("/dashboard/dealer").status_code == 302


def test_logout_requires_post(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    actions.login("dealer@example.com", "DEALER")
    assert client.get("/logout").status_code == 405
    assert client.get("/dashboard/dealer").status_code == 200


# --- 17-18. Forgot password and reset -------------------------------------------------------
def _token(link):
    return re.search(r"/reset-password/([^/?#]+)", link).group(1)


def test_forgot_password_does_not_reveal_accounts(actions, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")

    known = client.post("/forgot-password", data={"email": "dealer@example.com"}, follow_redirects=True)
    unknown = client.post("/forgot-password", data={"email": "nobody@example.com"}, follow_redirects=True)

    message = b"If an account is registered with that email address"
    assert message in known.data and message in unknown.data
    assert known.status_code == unknown.status_code == 200
    assert len(reset_links) == 1  # only the real account gets a link


def test_password_reset(actions, app, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    actions.login("dealer@example.com", "DEALER")  # an existing session
    visitor = app.test_client()

    visitor.post("/forgot-password", data={"email": "dealer@example.com"})
    token = _token(reset_links[0])
    assert visitor.get(f"/reset-password/{token}").status_code == 200

    mismatch = visitor.post(
        f"/reset-password/{token}",
        data={"password": "NewPaint999", "confirm_password": "Other999999"},
    )
    assert b"Password and confirm password do not match." in mismatch.data

    done = visitor.post(
        f"/reset-password/{token}",
        data={"password": "NewPaint999", "confirm_password": "NewPaint999"},
        follow_redirects=True,
    )
    assert b"Your password has been updated." in done.data
    assert check_password_hash(actions.user("dealer@example.com")["password_hash"], "NewPaint999")

    # Old password no longer works, new one does.
    assert INVALID in actions.login("dealer@example.com", "DEALER", client=visitor).data
    assert actions.login("dealer@example.com", "DEALER", password="NewPaint999", client=visitor).status_code == 302

    # The link is single-use, and sessions opened with the old password are closed.
    reused = visitor.get(f"/reset-password/{token}", follow_redirects=True)
    assert b"invalid or has expired" in reused.data
    assert client.get("/dashboard/dealer").status_code == 302


def test_reset_token_expires_and_rejects_tampering(actions, app, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    token = _token(reset_links[0])

    tampered = client.get(f"/reset-password/{token[:-2]}xx", follow_redirects=True)
    assert b"invalid or has expired" in tampered.data

    app.config["RESET_TOKEN_MAX_AGE"] = -1
    expired = client.get(f"/reset-password/{token}", follow_redirects=True)
    assert b"invalid or has expired" in expired.data


# --- Extra security checks ----------------------------------------------------------------------
def test_login_lockout_after_repeated_failures(actions, app):
    actions.approved_user("DEALER", "dealer@example.com")
    for _ in range(app.config["MAX_LOGIN_ATTEMPTS"]):
        assert INVALID in actions.login("dealer@example.com", "DEALER", password="WrongPass1").data

    # Even the correct password is refused while the lockout is active.
    locked = actions.login("dealer@example.com", "DEALER")
    assert b"Too many failed login attempts." in locked.data
    assert locked.status_code == 401


def test_csrf_token_is_required():
    app = create_app({"TESTING": True, "SECRET_KEY": "test", "DB_NAME": TEST_DB_NAME})
    client = app.test_client()

    response = client.post(
        "/login", data={"email": "a@example.com", "password": "x", "role": "DEALER"}
    )
    assert response.status_code == 302  # rejected before any credential check
    page = client.get("/login")
    assert b"Your session has expired. Please submit the form again." in page.data

    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    with_token = client.post(
        "/login",
        data={"email": "a@example.com", "password": "x", "role": "DEALER", "csrf_token": token},
    )
    assert INVALID in with_token.data


def test_security_headers_and_cookie_flags(actions, client):
    actions.approved_user("DEALER", "dealer@example.com")
    response = actions.login("dealer@example.com", "DEALER", remember="on")

    cookies = response.headers.getlist("Set-Cookie")
    session_cookie = next(c for c in cookies if c.startswith("coatwise_session="))
    remember_cookie = next(c for c in cookies if c.startswith("coatwise_remember="))
    for cookie in (session_cookie, remember_cookie):
        assert "HttpOnly" in cookie and "SameSite=Lax" in cookie

    page = client.get("/dashboard/dealer")
    assert page.headers["Cache-Control"] == "no-store"
    assert page.headers["X-Frame-Options"] == "DENY"
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]


def test_sql_injection_attempt_is_harmless(actions, app):
    actions.approved_user("DEALER", "dealer@example.com")
    response = actions.login("' OR '1'='1' -- ", "DEALER", password="' OR '1'='1")
    assert INVALID in response.data

    from database import db

    with app.app_context():
        assert db.query_one("SELECT COUNT(*) AS n FROM users")["n"] == 1

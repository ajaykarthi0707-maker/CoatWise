"""Forgot password and reset: every role, link validity, request limits, e-mail
sending (with a fake SMTP server, nothing is really sent), no reset links in a
cloud host's logs, and the startup warnings.

Runs only against the isolated local test database (coatwise_test_db).
Run with:  python -m pytest -v tests/test_password_reset.py"""
import logging
import re

import pytest
from werkzeug.security import check_password_hash

from modules import authentication
from tests.conftest import PASSWORD, TEST_DB_NAME
from tests.test_cloud_settings import start

INVALID = b"Invalid email address or password."
LINK_INVALID = b"invalid or has expired"
REQUESTED = b"If an account is registered with that email address"
TOO_MANY = b"Too many password reset requests."
NEW_PASSWORD = "Fresh2Paint99"


def _token(link):
    return re.search(r"/reset-password/([^/?#]+)", link).group(1)


def _reset(client, token, password=NEW_PASSWORD, confirm=None):
    return client.post(
        f"/reset-password/{token}",
        data={"password": password, "confirm_password": confirm or password},
        follow_redirects=True,
    )


def test_tests_use_the_isolated_database(app):
    assert app.config["DB_NAME"] == TEST_DB_NAME != "coatwise_demo"
    assert app.config["DB_HOST"] in ("127.0.0.1", "localhost")


# --- Every role -------------------------------------------------------------------------------
@pytest.mark.parametrize("role", ["MANUFACTURER", "DISTRIBUTOR", "DEALER", "ADMIN"])
def test_every_role_can_reset_and_log_in_with_the_new_password(actions, app, client, reset_links, role):
    email = f"{role.lower()}@example.com"
    if role == "ADMIN":
        actions.create_admin(email)
    else:
        actions.approved_user(role, email)
    before = actions.user(email)

    client.post("/forgot-password", data={"email": email})
    done = _reset(client, _token(reset_links[0]))
    assert b"Your password has been updated." in done.data
    assert b"Login" in done.data or b"login" in done.data  # back on the login page

    after = actions.user(email)
    assert check_password_hash(after["password_hash"], NEW_PASSWORD)
    # Nothing else about the account changes: role, status, details.
    for column in ("role", "account_status", "email", "full_name", "company_name", "phone"):
        assert after[column] == before[column]

    assert INVALID in actions.login(email, role).data  # old password refused
    assert actions.login(email, role, password=NEW_PASSWORD).status_code == 302


# --- Link validity ---------------------------------------------------------------------------
def test_weak_or_mismatched_passwords_are_refused_and_nothing_changes(actions, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    stored = actions.user("dealer@example.com")["password_hash"]
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    token = _token(reset_links[0])

    for password, confirm, message in (
        ("short1", None, b"at least 8 characters"),
        ("onlyletters", None, b"at least one letter and one number"),
        ("12345678", None, b"at least one letter and one number"),
        ("Good12345", "Other12345", b"Password and confirm password do not match."),
    ):
        response = _reset(client, token, password, confirm)
        assert message in response.data, password
    assert actions.user("dealer@example.com")["password_hash"] == stored
    # The link still works after refused attempts.
    assert b"Your password has been updated." in _reset(client, token).data


def test_every_open_link_stops_working_once_one_is_used(actions, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    first, second = (_token(link) for link in reset_links)

    assert b"Your password has been updated." in _reset(client, second).data
    for token in (first, second):
        assert LINK_INVALID in client.get(f"/reset-password/{token}", follow_redirects=True).data
        assert LINK_INVALID in _reset(client, token, "Another2Pass").data
    assert check_password_hash(actions.user("dealer@example.com")["password_hash"], NEW_PASSWORD)


def test_expired_garbage_and_foreign_tokens_are_refused(actions, app, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    token = _token(reset_links[0])

    for bad in ("", "x", "not-a-token", token[:-3] + "abc", token.upper()):
        if bad:
            assert LINK_INVALID in client.get(f"/reset-password/{bad}", follow_redirects=True).data

    # Signed with another SECRET_KEY: refused.
    other = app.config["SECRET_KEY"]
    app.config["SECRET_KEY"] = "another-secret"
    with app.app_context():
        foreign = authentication.generate_reset_token(actions.user("dealer@example.com"))
    app.config["SECRET_KEY"] = other
    assert LINK_INVALID in client.get(f"/reset-password/{foreign}", follow_redirects=True).data

    # 30 minutes by default; past the limit the link is refused.
    assert app.config["RESET_TOKEN_MAX_AGE"] == 1800
    app.config["RESET_TOKEN_MAX_AGE"] = -1
    assert LINK_INVALID in _reset(client, token).data
    assert check_password_hash(actions.user("dealer@example.com")["password_hash"], PASSWORD)


# --- Request limits --------------------------------------------------------------------------
def test_reset_emails_per_address_are_limited_without_revealing_accounts(actions, app, client, reset_links):
    actions.approved_user("DEALER", "dealer@example.com")
    limit = app.config["RESET_REQUESTS_PER_EMAIL"]
    assert limit == 3
    app.config["RESET_REQUESTS_PER_IP"] = 100  # only the per-address limit here

    for _ in range(limit + 2):
        known = client.post("/forgot-password", data={"email": "dealer@example.com"}, follow_redirects=True)
        unknown = client.post("/forgot-password", data={"email": "nobody@example.com"}, follow_redirects=True)
        # Same answer every time, within the limit or past it, account or not.
        assert known.status_code == unknown.status_code == 200
        assert REQUESTED in known.data and REQUESTED in unknown.data
    assert len(reset_links) == limit  # no further e-mails past the limit

    # Another address is not affected.
    actions.approved_user("MANUFACTURER", "maker@example.com")
    client.post("/forgot-password", data={"email": "maker@example.com"})
    assert len(reset_links) == limit + 1

    # Upper-case spelling is the same address.
    client.post("/forgot-password", data={"email": "DEALER@Example.com"})
    assert len(reset_links) == limit + 1


def test_requests_per_ip_are_limited(actions, app, client, reset_links):
    app.config["RESET_REQUESTS_PER_IP"] = 4
    for n in range(4):
        response = client.post("/forgot-password", data={"email": f"user{n}@example.com"})
        assert response.status_code == 302

    refused = client.post("/forgot-password", data={"email": "user9@example.com"})
    assert refused.status_code == 429 and TOO_MANY in refused.data
    invalid = client.post("/forgot-password", data={"email": "not-an-email"})
    assert invalid.status_code == 429  # checked before anything else

    # A different visitor IP still gets through.
    actions.approved_user("DEALER", "dealer@example.com")
    other = client.post("/forgot-password", data={"email": "dealer@example.com"},
                        environ_base={"REMOTE_ADDR": "10.1.2.3"})
    assert other.status_code == 302 and len(reset_links) == 1


def test_limits_are_per_app_and_zero_switches_them_off(app, client, reset_links):
    app.config["RESET_REQUESTS_PER_IP"] = 0
    app.config["RESET_REQUESTS_PER_EMAIL"] = 0
    for _ in range(15):
        assert client.post("/forgot-password", data={"email": "a@example.com"}).status_code == 302


def test_limiter_window_slides(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(authentication.time, "monotonic", lambda: clock[0])
    limiter = authentication._RequestLimiter()

    assert limiter.allow("k", 2, 60) and limiter.allow("k", 2, 60)
    assert not limiter.allow("k", 2, 60)
    clock[0] += 30
    assert not limiter.allow("k", 2, 60)  # refused requests are not counted
    clock[0] += 31
    assert limiter.allow("k", 2, 60)  # the first two left the window


def test_limiter_memory_stays_bounded(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(authentication.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(authentication._RequestLimiter, "_MAX_KEYS", 5)
    limiter = authentication._RequestLimiter()
    for n in range(6):
        limiter.allow(n, 3, 60)
    clock[0] += 120
    limiter.allow("new", 3, 60)
    assert set(limiter._hits) == {"new"}


# --- E-mail sending and logs ----------------------------------------------------------------
class FakeSMTP:
    sent = []
    fail = False

    def __init__(self, host, port, timeout=None, **kwargs):
        self.calls = [("connect", host, port)]
        FakeSMTP.last = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message):
        if FakeSMTP.fail:
            raise OSError("connection refused")
        FakeSMTP.sent.append(message)


@pytest.fixture()
def fake_smtp(app, monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr(authentication.smtplib, "SMTP", FakeSMTP)

    class Inline:  # run the background sender at once, so the test can check it
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(authentication.threading, "Thread", Inline)
    app.config.update(MAIL_SERVER="smtp.test.invalid", MAIL_PORT=2525, MAIL_USE_TLS=True,
                      MAIL_USE_SSL=False, MAIL_USERNAME="smtp-user", MAIL_PASSWORD="smtp-secret",
                      MAIL_DEFAULT_SENDER="CoatWise <no-reply@test.invalid>",
                      APP_BASE_URL="https://coatwise.test.invalid")
    return FakeSMTP


def test_reset_email_is_sent_by_smtp(actions, client, fake_smtp, caplog):
    actions.approved_user("DISTRIBUTOR", "dist@example.com")
    caplog.set_level(logging.DEBUG)
    client.post("/forgot-password", data={"email": "dist@example.com"})

    [message] = fake_smtp.sent
    assert fake_smtp.last.calls == [("connect", "smtp.test.invalid", 2525), ("starttls",),
                                    ("login", "smtp-user", "smtp-secret")]
    assert message["To"] == "dist@example.com"
    assert message["From"] == "CoatWise <no-reply@test.invalid>"
    assert message["Subject"] == "CoatWise - Reset your password"
    body = message.get_content()
    link = re.search(r"https://\S+", body).group(0)
    assert link.startswith("https://coatwise.test.invalid/reset-password/")
    assert "valid for 30 minutes" in body

    # The e-mailed link works.
    assert b"Your password has been updated." in _reset(client, _token(link)).data
    # Sending never logs the link or the SMTP password.
    assert _token(link) not in caplog.text and "smtp-secret" not in caplog.text


def test_smtp_failure_is_logged_without_the_link_and_hidden_from_the_visitor(actions, client, fake_smtp, caplog):
    actions.approved_user("DEALER", "dealer@example.com")
    fake_smtp.fail = True
    response = client.post("/forgot-password", data={"email": "dealer@example.com"}, follow_redirects=True)
    assert response.status_code == 200 and REQUESTED in response.data
    assert "Could not send the password reset e-mail." in caplog.text
    assert "/reset-password/" not in caplog.text


def test_cloud_host_never_logs_the_reset_link(actions, app, client, caplog):
    actions.approved_user("DEALER", "dealer@example.com")
    user_id = actions.user("dealer@example.com")["id"]
    app.config.update(IS_CLOUD=True, MAIL_SERVER="")
    caplog.set_level(logging.DEBUG)

    response = client.post("/forgot-password", data={"email": "dealer@example.com"}, follow_redirects=True)
    assert REQUESTED in response.data
    assert "/reset-password/" not in caplog.text
    assert "dealer@example.com" not in caplog.text
    assert f"user id {user_id} was not sent" in caplog.text


def test_local_development_still_prints_the_link(actions, app, client, caplog):
    actions.approved_user("DEALER", "dealer@example.com")
    assert app.config["IS_CLOUD"] is False
    caplog.set_level(logging.DEBUG)
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    link = re.search(r"http://\S+/reset-password/\S+", caplog.text).group(0)
    assert b"Set a new password" in client.get(link.split("localhost", 1)[-1]).data


# --- Startup warnings (no database connection is made) ---------------------------------------
CLOUD_ENV = {"RENDER": "true", "DB_HOST": "db.example.com", "DB_USER": "app",
             "DB_PASSWORD": "pw", "DB_NAME": "coatwise_demo"}


MAIL_KEYS = ("APP_BASE_URL", "MAIL_SERVER", "MAIL_PASSWORD", "MAIL_USERNAME",
             "MAIL_DEFAULT_SENDER", "MAIL_PROVIDER", "BREVO_API_KEY", "MAIL_SENDER_NAME")


def _start_cloud(monkeypatch, **extra):
    for key in MAIL_KEYS:
        monkeypatch.delenv(key, raising=False)
    return start(monkeypatch, {**CLOUD_ENV, **extra})


def test_cloud_startup_warns_about_missing_smtp_and_base_url(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    app = _start_cloud(monkeypatch)
    assert app.config["IS_CLOUD"] is True  # started anyway
    assert "APP_BASE_URL is not set" in caplog.text
    assert "MAIL_SERVER is not set" in caplog.text
    assert "db.example.com" not in caplog.text and "pw" not in caplog.text.split()


def test_cloud_startup_is_quiet_when_both_are_set(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    _start_cloud(monkeypatch, APP_BASE_URL="https://coatwise.example.com",
                 MAIL_SERVER="smtp.example.com", MAIL_PASSWORD="mail-secret")
    assert "APP_BASE_URL is not set" not in caplog.text
    assert "MAIL_SERVER is not set" not in caplog.text
    assert "mail-secret" not in caplog.text


def test_local_startup_gives_no_cloud_warnings(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    for key in MAIL_KEYS:
        monkeypatch.delenv(key, raising=False)
    app = start(monkeypatch, {"RENDER": "false"})
    assert app.config["IS_CLOUD"] is False
    assert "is not set" not in caplog.text


# --- Sender display name ---------------------------------------------------------------------
@pytest.mark.parametrize("sender", ["no-reply@test.invalid",
                                    "ajayproject0707 <no-reply@test.invalid>"])
def test_smtp_sender_name_is_coatwise(actions, app, client, fake_smtp, sender):
    """A bare address, or one with a mailbox name, is still shown as CoatWise."""
    app.config["MAIL_DEFAULT_SENDER"] = sender
    actions.approved_user("DEALER", "dealer@example.com")
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    [message] = fake_smtp.sent
    assert message["From"] == "CoatWise <no-reply@test.invalid>"
    assert message["From"].addresses[0].display_name == "CoatWise"
    assert message["From"].addresses[0].addr_spec == "no-reply@test.invalid"


def test_smtp_sender_name_can_be_configured(actions, app, client, fake_smtp):
    app.config["MAIL_SENDER_NAME"] = "CoatWise Support"
    actions.approved_user("DEALER", "dealer@example.com")
    client.post("/forgot-password", data={"email": "dealer@example.com"})
    assert fake_smtp.sent[0]["From"] == "CoatWise Support <no-reply@test.invalid>"


@pytest.mark.parametrize("value, expected", [(None, "CoatWise"), ("", "CoatWise"),
                                             ("   ", "CoatWise"), ("CoatWise Support", "CoatWise Support")])
def test_sender_name_setting_defaults_to_coatwise(monkeypatch, value, expected):
    import importlib
    import config as config_module
    if value is None:
        monkeypatch.delenv("MAIL_SENDER_NAME", raising=False)
    else:
        monkeypatch.setenv("MAIL_SENDER_NAME", value)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    try:
        assert importlib.reload(config_module).Config.MAIL_SENDER_NAME == expected
    finally:
        monkeypatch.undo()
        importlib.reload(config_module)

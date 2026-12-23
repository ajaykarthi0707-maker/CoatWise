"""Password-reset e-mail through Brevo's transactional e-mail API (HTTPS 443).

Every HTTP request is mocked: no test reaches the network or sends a real
e-mail (conftest.no_real_email blocks the real calls). Runs only against the
isolated local test database (coatwise_test_db).
Run with:  python -m pytest -v tests/test_password_reset_brevo.py"""
import io
import json
import logging
import re
import ssl
import urllib.error

import pytest

from modules import authentication
from tests.test_cloud_settings import start
from tests.test_password_reset import CLOUD_ENV, MAIL_KEYS, REQUESTED, _reset, _token

# Captured at import, before conftest.no_real_email replaces it in each test.
REAL_BREVO_POST = authentication._brevo_post

API_KEY = "xkeysib-TEST-0123456789abcdef-NOTREAL"
SENDER = "CoatWise <no-reply@coatwise.test.invalid>"


class FakeBrevo:
    """Stands in for _brevo_post: records each request, answers as told."""

    def __init__(self):
        self.calls = []
        self.status = 201
        self.answer = '{"messageId": "<test@smtp-relay.mailin.fr>"}'
        self.error = None

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "payload": json.loads(body), "headers": headers,
                           "timeout": timeout})
        if self.error:
            raise self.error
        return self.status, self.answer


class Inline:
    """Runs the background sender at once, so the test can check it."""

    def __init__(self, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture()
def brevo(app, monkeypatch):
    fake = FakeBrevo()
    monkeypatch.setattr(authentication, "_brevo_post", fake)
    monkeypatch.setattr(authentication.threading, "Thread", Inline)
    app.config.update(MAIL_PROVIDER="brevo", BREVO_API_KEY=API_KEY, MAIL_DEFAULT_SENDER=SENDER,
                      MAIL_SERVER="", APP_BASE_URL="https://coatwise.test.invalid")
    return fake


def _request_reset(client, email):
    return client.post("/forgot-password", data={"email": email}, follow_redirects=True)


def _assert_clean(log_text, *tokens):
    assert API_KEY not in log_text
    assert not re.search(r"/reset-password/(?!\[redacted\])", log_text)
    for token in tokens:
        assert token not in log_text


# --- Sending -----------------------------------------------------------------------------------
def test_reset_email_is_sent_through_the_brevo_api(actions, client, brevo, caplog):
    actions.approved_user("MANUFACTURER", "maker@example.com")
    caplog.set_level(logging.DEBUG)
    response = _request_reset(client, "maker@example.com")
    assert response.status_code == 200 and REQUESTED in response.data

    [call] = brevo.calls
    assert call["url"] == "https://api.brevo.com/v3/smtp/email"
    assert call["headers"] == {"api-key": API_KEY, "Content-Type": "application/json",
                               "Accept": "application/json"}
    assert call["timeout"] == 15
    payload = call["payload"]
    assert payload["sender"] == {"name": "CoatWise", "email": "no-reply@coatwise.test.invalid"}
    assert payload["to"] == [{"email": "maker@example.com", "name": "Asha Rao"}]
    assert payload["subject"] == "CoatWise - Reset your password"
    assert "valid for 30 minutes" in payload["textContent"]
    link = re.search(r"https://\S+", payload["textContent"]).group(0)
    assert link.startswith("https://coatwise.test.invalid/reset-password/")

    # The e-mailed link works once, as before.
    assert b"Your password has been updated." in _reset(client, _token(link)).data
    assert b"invalid or has expired" in client.get(link.split(".invalid", 1)[1],
                                                   follow_redirects=True).data
    # Logged: success, never the key, the link or the address.
    assert "accepted by Brevo" in caplog.text
    _assert_clean(caplog.text, _token(link), "maker@example.com")


@pytest.mark.parametrize("sender", ["no-reply@coatwise.test.invalid",
                                    "ajayproject0707 <no-reply@coatwise.test.invalid>"])
def test_brevo_sender_name_is_always_coatwise(actions, app, client, brevo, sender):
    """Brevo shows the account's sender name unless the request names one, so
    the request always carries CoatWise, and the verified address unchanged."""
    app.config["MAIL_DEFAULT_SENDER"] = sender
    actions.approved_user("DEALER", "dealer@example.com")
    _request_reset(client, "dealer@example.com")
    assert brevo.calls[0]["payload"]["sender"] == {"name": "CoatWise",
                                                   "email": "no-reply@coatwise.test.invalid"}


def test_brevo_sender_name_can_be_configured(actions, app, client, brevo):
    app.config["MAIL_SENDER_NAME"] = "CoatWise Support"
    actions.approved_user("DEALER", "dealer@example.com")
    _request_reset(client, "dealer@example.com")
    assert brevo.calls[0]["payload"]["sender"] == {"name": "CoatWise Support",
                                                   "email": "no-reply@coatwise.test.invalid"}


@pytest.mark.parametrize("sender", ["", "CoatWise", "not an address"])
def test_invalid_sender_is_refused_without_calling_brevo(actions, app, client, brevo, caplog, sender):
    app.config["MAIL_DEFAULT_SENDER"] = sender
    actions.approved_user("DEALER", "dealer@example.com")
    response = _request_reset(client, "dealer@example.com")
    assert REQUESTED in response.data
    assert brevo.calls == []
    assert "MAIL_DEFAULT_SENDER is not a valid sender address" in caplog.text


def test_unknown_addresses_send_nothing(client, brevo):
    response = _request_reset(client, "nobody@example.com")
    assert REQUESTED in response.data and brevo.calls == []


def test_rate_limit_still_applies_with_brevo(actions, app, client, brevo):
    actions.approved_user("DEALER", "dealer@example.com")
    for _ in range(app.config["RESET_REQUESTS_PER_EMAIL"] + 3):
        assert REQUESTED in _request_reset(client, "dealer@example.com").data
    assert len(brevo.calls) == app.config["RESET_REQUESTS_PER_EMAIL"] == 3


# --- Errors never leak the key or the token ------------------------------------------------------
@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
def test_api_errors_are_logged_without_key_or_token(actions, client, brevo, caplog, status):
    actions.approved_user("DEALER", "dealer@example.com")
    user_id = actions.user("dealer@example.com")["id"]
    # A hostile or verbose error body that echoes the key and a reset link.
    brevo.status = status
    brevo.answer = json.dumps({
        "code": "unauthorized",
        "message": f"Key {API_KEY} rejected for https://coatwise.test.invalid/reset-password/abc.def.ghi",
    })
    response = _request_reset(client, "dealer@example.com")
    assert response.status_code == 200 and REQUESTED in response.data  # visitor sees nothing

    assert f"user id {user_id} through Brevo (HTTP {status}, unauthorized:" in caplog.text
    _assert_clean(caplog.text, "abc.def.ghi", "dealer@example.com")
    link = re.search(r"https://\S+", brevo.calls[0]["payload"]["textContent"]).group(0)
    assert _token(link) not in caplog.text


def test_non_json_error_body_is_redacted_and_capped(actions, client, brevo, caplog):
    actions.approved_user("DEALER", "dealer@example.com")
    brevo.status = 502
    brevo.answer = f"<html>Bad gateway {API_KEY} " + "x" * 5000 + "</html>"
    _request_reset(client, "dealer@example.com")
    line = next(r.getMessage() for r in caplog.records if "HTTP 502" in r.getMessage())
    assert API_KEY not in line and len(line) < 500


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"),
    ssl.SSLError("certificate verify failed"),
    urllib.error.URLError("Name or service not known"),
    OSError(f"connection reset while sending api-key={API_KEY}"),
])
def test_network_errors_are_logged_without_key_traceback_or_token(actions, client, brevo, caplog, error):
    actions.approved_user("DEALER", "dealer@example.com")
    brevo.error = error
    response = _request_reset(client, "dealer@example.com")
    assert response.status_code == 200 and REQUESTED in response.data
    assert f"through Brevo ({type(error).__name__}:" in caplog.text
    assert "Traceback" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    link = re.search(r"https://\S+", brevo.calls[0]["payload"]["textContent"]).group(0)
    _assert_clean(caplog.text, _token(link))


def test_redact_removes_secrets_and_tokens():
    text = "key=SECRET123 url=https://x/reset-password/aaa.bbb.ccc?z and /reset-password/q1'"
    out = authentication._redact(text, "SECRET123", "", None)
    assert "SECRET123" not in out and "aaa.bbb.ccc" not in out and "q1" not in out
    assert out.count("/reset-password/[redacted]") == 2
    assert len(authentication._redact("y" * 1000)) == 300


# --- Not configured ------------------------------------------------------------------------------
def test_missing_api_key_on_cloud_logs_no_link(actions, app, client, brevo, caplog):
    app.config.update(BREVO_API_KEY="", IS_CLOUD=True)
    actions.approved_user("DEALER", "dealer@example.com")
    user_id = actions.user("dealer@example.com")["id"]
    caplog.set_level(logging.DEBUG)
    assert REQUESTED in _request_reset(client, "dealer@example.com").data
    assert brevo.calls == []
    assert f"BREVO_API_KEY is empty): the password reset e-mail for user id {user_id} was not sent" in caplog.text
    assert "/reset-password/" not in caplog.text and "dealer@example.com" not in caplog.text


def test_missing_api_key_locally_prints_the_link(actions, app, client, brevo, caplog):
    app.config.update(BREVO_API_KEY="", APP_BASE_URL="")
    actions.approved_user("DEALER", "dealer@example.com")
    caplog.set_level(logging.DEBUG)
    _request_reset(client, "dealer@example.com")
    assert brevo.calls == []
    assert re.search(r"BREVO_API_KEY is empty\). Password reset link for .*/reset-password/", caplog.text)


def test_unknown_provider_sends_nothing_and_logs_no_link(actions, app, client, brevo, caplog):
    app.config["MAIL_PROVIDER"] = "sendgrid"
    actions.approved_user("DEALER", "dealer@example.com")
    caplog.set_level(logging.DEBUG)
    assert REQUESTED in _request_reset(client, "dealer@example.com").data
    assert brevo.calls == []
    assert "MAIL_PROVIDER must be smtp or brevo" in caplog.text
    assert "/reset-password/" not in caplog.text


def test_smtp_provider_never_calls_brevo(actions, app, client, brevo, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, context=None):
            pass

        def login(self, *a):
            pass

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(authentication.smtplib, "SMTP", FakeSMTP)
    app.config.update(MAIL_PROVIDER="smtp", MAIL_SERVER="smtp.test.invalid")
    actions.approved_user("DEALER", "dealer@example.com")
    _request_reset(client, "dealer@example.com")
    assert len(sent) == 1 and brevo.calls == []


# --- The real HTTP function, with urlopen mocked -------------------------------------------------
class FakeResponse(io.BytesIO):
    status = 201

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_brevo_post_uses_https_post_with_verified_tls(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout, context):
        seen.update(url=req.full_url, method=req.get_method(), body=req.data,
                    key=req.get_header("Api-key"), timeout=timeout, context=context)
        return FakeResponse(b'{"messageId": "<1@x>"}')

    monkeypatch.setattr(authentication.urllib.request, "urlopen", fake_urlopen)
    status, answer = REAL_BREVO_POST("https://api.brevo.com/v3/smtp/email", b"{}",
                                     {"api-key": API_KEY}, timeout=15)
    assert (status, json.loads(answer)) == (201, {"messageId": "<1@x>"})
    assert seen["url"].startswith("https://") and seen["method"] == "POST"
    assert seen["key"] == API_KEY and seen["timeout"] == 15 and seen["body"] == b"{}"
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED and seen["context"].check_hostname


def test_brevo_post_returns_http_errors_as_status(monkeypatch):
    def fake_urlopen(req, timeout, context):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {},
                                     io.BytesIO(b'{"code": "unauthorized", "message": "Key not found"}'))

    monkeypatch.setattr(authentication.urllib.request, "urlopen", fake_urlopen)
    status, answer = REAL_BREVO_POST("https://api.brevo.com/v3/smtp/email", b"{}", {}, timeout=15)
    assert status == 401 and json.loads(answer)["code"] == "unauthorized"


def test_real_sending_is_blocked_during_tests():
    with pytest.raises(AssertionError, match="blocked in tests"):
        authentication._brevo_post("https://api.brevo.com/v3/smtp/email", b"{}", {}, 15)
    with pytest.raises(AssertionError, match="blocked in tests"):
        authentication.smtplib.SMTP("smtp.gmail.com", 587)


# --- Configuration and startup warnings ------------------------------------------------------------
@pytest.mark.parametrize("value, expected", [
    (None, "smtp"), ("", "smtp"), ("  ", "smtp"), ("smtp", "smtp"),
    ("brevo", "brevo"), (" Brevo ", "brevo"), ("BREVO", "brevo"),
])
def test_provider_setting_defaults_to_smtp(monkeypatch, value, expected):
    for key in MAIL_KEYS:
        monkeypatch.delenv(key, raising=False)
    env = {"RENDER": "false"}
    if value is not None:
        env["MAIL_PROVIDER"] = value
    assert start(monkeypatch, env).config["MAIL_PROVIDER"] == expected


def test_cloud_startup_warns_about_missing_brevo_settings(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    _start_cloud(monkeypatch, MAIL_PROVIDER="brevo", APP_BASE_URL="https://coatwise.example.com")
    assert "BREVO_API_KEY is not set" in caplog.text
    assert "MAIL_DEFAULT_SENDER is not set" in caplog.text
    assert "MAIL_SERVER is not set" not in caplog.text  # not needed for Brevo


def test_cloud_startup_is_quiet_with_complete_brevo_settings(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    _start_cloud(monkeypatch, MAIL_PROVIDER="brevo", BREVO_API_KEY=API_KEY,
                 MAIL_DEFAULT_SENDER=SENDER, APP_BASE_URL="https://coatwise.example.com")
    assert "is not set" not in caplog.text and "MAIL_PROVIDER must be" not in caplog.text
    assert API_KEY not in caplog.text


def test_startup_warns_about_an_unknown_provider(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    for key in MAIL_KEYS:
        monkeypatch.delenv(key, raising=False)
    start(monkeypatch, {"RENDER": "false", "MAIL_PROVIDER": "mailgun"})
    assert "MAIL_PROVIDER must be smtp or brevo" in caplog.text


def _start_cloud(monkeypatch, **extra):
    for key in MAIL_KEYS:
        monkeypatch.delenv(key, raising=False)
    return start(monkeypatch, {**CLOUD_ENV, **extra})

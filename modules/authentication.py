"""Login, logout, forgot-password and password reset."""
import hashlib
import json
import re
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from email.message import EmailMessage
from email.utils import formataddr, parseaddr

import certifi

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

from database.db import execute, query_one
from modules.activity import ACTION_LOGIN, ACTION_PASSWORD_CHANGED, log_activity
from modules.registration import clean_email, password_problem
from modules.role_management import (
    STATUS_APPROVED,
    STATUS_INACTIVE,
    STATUS_PENDING,
    STATUS_REJECTED,
    dashboard_url_for,
    normalize_role,
    role_label,
)

auth_bp = Blueprint("auth", __name__)

login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Please log in to access this page."
login_manager.login_message_category = "warning"
login_manager.session_protection = "strong"

# --- Messages ------------------------------------------------------------------
MSG_INVALID_CREDENTIALS = "Invalid email address or password."
MSG_ROLE_MISMATCH = "Selected role does not match your account."
MSG_PENDING = "Your account is awaiting administrator approval."
MSG_REJECTED = "Your registration has been rejected. Please contact the administrator."
MSG_INACTIVE = "Your account has been deactivated. Please contact the administrator."
MSG_RESET_REQUESTED = (
    "If an account is registered with that email address, "
    "a password reset link has been sent to it."
)
MSG_RESET_TOO_MANY = (
    "Too many password reset requests. Please try again in {minutes} minutes."
)
MSG_RESET_LINK_INVALID = (
    "This password reset link is invalid or has expired. Please request a new one."
)

_RESET_SALT = "coatwise-password-reset"
# Checked when the e-mail is unknown, so that response time does not reveal
# whether an account exists.
_DUMMY_HASH = generate_password_hash("coatwise-timing-equalizer")


# --- User model ------------------------------------------------------------------
def _fingerprint(password_hash):
    """Short digest of the stored hash; changes whenever the password changes."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]


class User(UserMixin):
    def __init__(self, row):
        self.id = row["id"]
        self.full_name = row["full_name"]
        self.company_name = row["company_name"]
        self.email = row["email"]
        self.phone = row["phone"]
        self.company_address = row["company_address"]
        self.created_at = row["created_at"]
        self.role = row["role"]
        self.account_status = row["account_status"]
        self._password_hash = row["password_hash"]

    @property
    def role_label(self):
        return role_label(self.role)

    def get_id(self):
        # Binding the session to the password fingerprint signs the user out
        # everywhere (sessions and remember-me cookies) when the password changes.
        return f"{self.id}.{_fingerprint(self._password_hash)}"


@login_manager.user_loader
def load_user(session_id):
    """Reload the user from MySQL on every request.

    Returning None signs the visitor out, which happens as soon as the account
    stops being APPROVED or its password changes.
    """
    user_id, _, fingerprint = str(session_id).partition(".")
    if not user_id.isdigit():
        return None
    row = query_one("SELECT * FROM users WHERE id = %s", (int(user_id),))
    if row is None or row["account_status"] != STATUS_APPROVED:
        return None
    if fingerprint != _fingerprint(row["password_hash"]):
        return None
    return User(row)


# --- Login attempt protection ------------------------------------------------------
def _client_ip():
    return request.remote_addr or "unknown"


def _is_locked_out(email):
    cfg = current_app.config
    minutes = cfg["LOGIN_LOCKOUT_MINUTES"]
    by_email = query_one(
        "SELECT COUNT(*) AS n FROM login_attempts "
        "WHERE email = %s AND attempted_at > NOW() - INTERVAL %s MINUTE",
        (email, minutes),
    )["n"]
    by_ip = query_one(
        "SELECT COUNT(*) AS n FROM login_attempts "
        "WHERE ip_address = %s AND attempted_at > NOW() - INTERVAL %s MINUTE",
        (_client_ip(), minutes),
    )["n"]
    limit = cfg["MAX_LOGIN_ATTEMPTS"]
    # A single address is allowed more failures in total, as an office may
    # share one IP, but is still stopped from guessing across many accounts.
    return by_email >= limit or by_ip >= limit * 4


def _record_failed_attempt(email):
    execute(
        "INSERT INTO login_attempts (email, ip_address) VALUES (%s, %s)",
        (email[:255], _client_ip()),
    )
    # Keep the table small.
    execute("DELETE FROM login_attempts WHERE attempted_at < NOW() - INTERVAL 1 DAY")


def _clear_failed_attempts(email):
    execute("DELETE FROM login_attempts WHERE email = %s", (email,))


# --- Login / logout ------------------------------------------------------------------
@auth_bp.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(dashboard_url_for(current_user.role))
    return redirect(url_for("auth.login"))


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(dashboard_url_for(current_user.role))

    if request.method == "POST":
        error = _attempt_login()
        if error is None:
            return redirect(dashboard_url_for(current_user.role))
        flash(error, "danger")
        return render_template("login.html", form=request.form), 401

    return render_template("login.html", form={})


def _attempt_login():
    """Authenticate the posted credentials. Returns an error message or None."""
    raw_email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""
    selected_role = normalize_role(request.form.get("role"))
    remember = request.form.get("remember") == "on"

    if not raw_email or not password:
        return "Please enter your email address and password."
    if selected_role is None:
        return "Please select your role."

    email = raw_email[:255]
    if _is_locked_out(email):
        return (
            "Too many failed login attempts. Please try again in "
            f"{current_app.config['LOGIN_LOCKOUT_MINUTES']} minutes."
        )

    # 1. Does the e-mail exist?  2. Does the password match the stored hash?
    row = query_one("SELECT * FROM users WHERE email = %s", (email,))
    password_ok = check_password_hash(
        row["password_hash"] if row else _DUMMY_HASH, password
    )
    if row is None or not password_ok:
        _record_failed_attempt(email)
        return MSG_INVALID_CREDENTIALS

    # 3. Approved?  4. Active?
    status = row["account_status"]
    if status == STATUS_PENDING:
        return MSG_PENDING
    if status == STATUS_REJECTED:
        return MSG_REJECTED
    if status == STATUS_INACTIVE:
        return MSG_INACTIVE
    if status != STATUS_APPROVED:
        return MSG_INVALID_CREDENTIALS

    # 5. The role chosen in the form must match the role stored in MySQL.
    if selected_role != row["role"]:
        _record_failed_attempt(email)
        return MSG_ROLE_MISMATCH

    # 6. Create the authenticated session (fresh session, to prevent fixation).
    _clear_failed_attempts(email)
    session.clear()
    session.permanent = True
    login_user(User(row), remember=remember)
    log_activity(row["id"], ACTION_LOGIN)
    return None


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    session.clear()
    flash("You have been logged out successfully.", "success")
    return redirect(url_for("auth.login"))


# --- Forgot password / reset ------------------------------------------------------------
def _serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=_RESET_SALT)


def generate_reset_token(row):
    """Signed, time-limited token. Including the password fingerprint makes it
    single-use: once the password changes, the token no longer matches."""
    return _serializer().dumps(
        {"uid": row["id"], "fp": _fingerprint(row["password_hash"])}
    )


def _user_for_reset_token(token):
    try:
        payload = _serializer().loads(
            token, max_age=current_app.config["RESET_TOKEN_MAX_AGE"]
        )
    except (SignatureExpired, BadSignature):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("uid"), int):
        return None
    row = query_one("SELECT * FROM users WHERE id = %s", (payload["uid"],))
    if row is None or payload.get("fp") != _fingerprint(row["password_hash"]):
        return None
    return row


def _reset_url(token):
    base = current_app.config["APP_BASE_URL"]
    if base:
        return base + url_for("auth.reset_password", token=token)
    return url_for("auth.reset_password", token=token, _external=True)


def _send_email(app, message):
    cfg = app.config
    try:
        if cfg["MAIL_USE_SSL"]:
            server = smtplib.SMTP_SSL(
                cfg["MAIL_SERVER"],
                cfg["MAIL_PORT"],
                timeout=15,
                context=ssl.create_default_context(),
            )
        else:
            server = smtplib.SMTP(cfg["MAIL_SERVER"], cfg["MAIL_PORT"], timeout=15)
        with server:
            if cfg["MAIL_USE_TLS"] and not cfg["MAIL_USE_SSL"]:
                server.starttls(context=ssl.create_default_context())
            if cfg["MAIL_USERNAME"]:
                server.login(cfg["MAIL_USERNAME"], cfg["MAIL_PASSWORD"])
            server.send_message(message)
    except Exception:  # noqa: BLE001 - never let a mail failure reach the visitor
        app.logger.exception("Could not send the password reset e-mail.")


# --- Brevo transactional e-mail API (HTTPS, port 443) ---------------------------------
MAIL_PROVIDERS = ("smtp", "brevo")
BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
_RESET_PATH = re.compile(r"/reset-password/[^\s\"'<>]+")


def _redact(text, *secrets):
    """Text safe to log: secrets and reset tokens removed, length capped."""
    text = str(text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return _RESET_PATH.sub("/reset-password/[redacted]", text)[:300]


def _brevo_post(url, body, headers, timeout):
    """POST to the Brevo API. Returns (HTTP status, response text). Tests replace
    this function, so automated tests never reach the network."""
    request_ = urllib.request.Request(url, data=body, headers=headers, method="POST")
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request_, timeout=timeout, context=context) as response:
            return response.status, response.read(4000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # 4xx / 5xx: still a readable answer
        return exc.code, exc.read(4000).decode("utf-8", "replace")


def _sender(cfg):
    """(display name, address) for reset e-mails: the address comes from
    MAIL_DEFAULT_SENDER and the name is always MAIL_SENDER_NAME (CoatWise by
    default), so the inbox never shows a mailbox or account name instead."""
    _, address = parseaddr(cfg.get("MAIL_DEFAULT_SENDER") or "")
    name = (cfg.get("MAIL_SENDER_NAME") or "").strip() or "CoatWise"
    return name, address


def _send_brevo(app, user_id, to_email, to_name, subject, text, reset_url):
    cfg = app.config
    api_key = cfg["BREVO_API_KEY"]
    sender_name, sender_email = _sender(cfg)
    if "@" not in sender_email:
        app.logger.error(
            "Could not send the password reset e-mail for user id %s through Brevo: "
            "MAIL_DEFAULT_SENDER is not a valid sender address.", user_id)
        return

    payload = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to_email, "name": to_name}],
        "subject": subject,
        "textContent": text,
    }
    headers = {
        "api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        status, answer = _brevo_post(
            BREVO_API_URL, json.dumps(payload).encode("utf-8"), headers, timeout=15)
    except Exception as exc:  # noqa: BLE001 - network error, timeout, TLS failure
        # No traceback: only the error type and a redacted message are logged.
        app.logger.error(
            "Could not send the password reset e-mail for user id %s through Brevo "
            "(%s: %s).", user_id, type(exc).__name__, _redact(exc, api_key, reset_url))
        return

    if 200 <= status < 300:
        app.logger.info("Password reset e-mail for user id %s accepted by Brevo.", user_id)
        return
    try:
        error = json.loads(answer)
        detail = f"{error.get('code', '')}: {error.get('message', '')}"
    except (ValueError, AttributeError):
        detail = answer
    app.logger.error(
        "Could not send the password reset e-mail for user id %s through Brevo "
        "(HTTP %s, %s).", user_id, status, _redact(detail, api_key, reset_url))


def _mail_configured(cfg):
    if cfg["MAIL_PROVIDER"] == "brevo":
        return bool(cfg["BREVO_API_KEY"])
    return bool(cfg["MAIL_SERVER"])


def send_reset_email(row, reset_url):
    app = current_app._get_current_object()
    cfg = app.config
    minutes = cfg["RESET_TOKEN_MAX_AGE"] // 60
    provider = cfg["MAIL_PROVIDER"]

    if provider not in MAIL_PROVIDERS:
        app.logger.error(
            "MAIL_PROVIDER must be smtp or brevo: the password reset e-mail for "
            "user id %s was not sent.", row["id"])
        return

    if not _mail_configured(cfg):
        missing = "BREVO_API_KEY" if provider == "brevo" else "MAIL_SERVER"
        if cfg.get("IS_CLOUD"):
            # Never write a reset link (or the address) to a cloud host's logs,
            # where anyone who can read them could take over the account.
            app.logger.warning(
                "E-mail is not configured (%s is empty): the password reset "
                "e-mail for user id %s was not sent.",
                missing,
                row["id"],
            )
            return
        # Local development only: write the link to the server console so the
        # flow can still be used without an e-mail provider.
        app.logger.warning(
            "E-mail is not configured (%s is empty). Password reset link for %s: %s",
            missing,
            row["email"],
            reset_url,
        )
        return

    subject = "CoatWise - Reset your password"
    text = render_template(
        "email/reset_password.txt",
        full_name=row["full_name"],
        reset_url=reset_url,
        minutes=minutes,
    )
    if provider == "brevo":
        target = _send_brevo
        args = (app, row["id"], row["email"], row["full_name"], subject, text, reset_url)
    else:
        message = EmailMessage()
        message["Subject"] = subject
        sender_name, sender_email = _sender(cfg)
        # An unparsable sender is passed on unchanged, as before.
        message["From"] = (formataddr((sender_name, sender_email)) if "@" in sender_email
                           else cfg["MAIL_DEFAULT_SENDER"])
        message["To"] = row["email"]
        message.set_content(text)
        target, args = _send_email, (app, message)
    # Sent in the background so the response time is the same whether or not
    # the address belongs to an account.
    threading.Thread(target=target, args=args, daemon=True).start()


class _RequestLimiter:
    """Sliding-window request counter kept in this worker's memory.

    No database table is used, so the counts are per app worker and start again
    when the app restarts; that is enough to stop one visitor flooding an inbox
    or sending reset e-mails to many addresses.
    """

    _MAX_KEYS = 10_000

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key, limit, window_seconds):
        """Count one request for key. False when key already used its limit
        within the window (the refused request is not counted). limit <= 0
        switches the limit off."""
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            if len(self._hits) > self._MAX_KEYS:
                self._hits = {k: q for k, q in self._hits.items() if q and q[-1] > cutoff}
            hits = self._hits.setdefault(key, deque())
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True


def _reset_limiter():
    return current_app.extensions.setdefault("coatwise_reset_limiter", _RequestLimiter())


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(dashboard_url_for(current_user.role))

    if request.method == "POST":
        cfg = current_app.config
        minutes = cfg["RESET_REQUEST_WINDOW_MINUTES"]
        window = minutes * 60
        limiter = _reset_limiter()

        # Per visitor IP: says so openly, as it reveals nothing about accounts.
        if not limiter.allow(("ip", _client_ip()), cfg["RESET_REQUESTS_PER_IP"], window):
            flash(MSG_RESET_TOO_MANY.format(minutes=minutes), "danger")
            return render_template("forgot_password.html"), 429

        email = clean_email(request.form.get("email"))
        if email is None:
            flash("Please enter a valid email address.", "danger")
            return render_template("forgot_password.html"), 400

        # Per email address: counted whether or not an account exists, and when
        # the limit is reached no e-mail is sent but the visitor sees the usual
        # message, so the limit cannot be used to discover accounts.
        within_limit = limiter.allow(("email", email), cfg["RESET_REQUESTS_PER_EMAIL"], window)
        row = query_one("SELECT * FROM users WHERE email = %s", (email,))
        if row is not None and within_limit:
            send_reset_email(row, _reset_url(generate_reset_token(row)))

        # The same message is shown whether or not the account exists.
        flash(MSG_RESET_REQUESTED, "info")
        return redirect(url_for("auth.login"))

    return render_template("forgot_password.html")


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    row = _user_for_reset_token(token)
    if row is None:
        flash(MSG_RESET_LINK_INVALID, "danger")
        return redirect(url_for("auth.forgot_password"))

    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        error = password_problem(password)
        if error is None and password != confirm_password:
            error = "Password and confirm password do not match."
        if error:
            flash(error, "danger")
            return render_template("reset_password.html", token=token), 400

        execute(
            "UPDATE users SET password_hash = %s WHERE id = %s",
            (generate_password_hash(password), row["id"]),
        )
        _clear_failed_attempts(row["email"])
        log_activity(row["id"], ACTION_PASSWORD_CHANGED, "Reset by e-mail link")
        logout_user()
        session.clear()
        flash(
            "Your password has been updated. Please log in with your new password.",
            "success",
        )
        return redirect(url_for("auth.login"))

    return render_template("reset_password.html", token=token)

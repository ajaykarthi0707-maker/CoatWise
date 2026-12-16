"""CoatWise configuration.

Every setting is read from environment variables (or a local .env file), so no
secret ever has to be written into the source code.
"""
import os
from datetime import timedelta

from dotenv import load_dotenv

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
# override=True: values in .env always win over ones already in the process
# environment. Without it, the debug server's automatic restarts keep the
# values from when it was first started, so editing .env (for example a new
# DB_PASSWORD) had no effect until the server was stopped by hand.
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)


def _as_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class Config:
    # --- Core -------------------------------------------------------------
    SECRET_KEY = os.environ.get("SECRET_KEY")
    APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")

    # --- MySQL ------------------------------------------------------------
    DB_HOST = os.environ.get("DB_HOST", "127.0.0.1")
    DB_PORT = int(os.environ.get("DB_PORT", "3306"))
    DB_USER = os.environ.get("DB_USER", "root")
    DB_PASSWORD = os.environ.get("DB_PASSWORD", "")
    DB_NAME = os.environ.get("DB_NAME", "coatwise_db")

    # --- Session security ---------------------------------------------------
    SESSION_COOKIE_NAME = "coatwise_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Set SESSION_COOKIE_SECURE=true in .env once the site is served over HTTPS.
    SESSION_COOKIE_SECURE = _as_bool(os.environ.get("SESSION_COOKIE_SECURE"))
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)

    # --- "Remember me" cookie ----------------------------------------------
    REMEMBER_COOKIE_NAME = "coatwise_remember"
    REMEMBER_COOKIE_DURATION = timedelta(days=14)
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE

    # --- CSRF ---------------------------------------------------------------
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = 3600  # seconds

    # --- Batch expiry -----------------------------------------------------------
    # A completed batch expires this many months after its manufacturing date
    # (the manufacturer can change the date on the batch page), and shows
    # "Expiring soon" this many days before. Expired batches are not sold.
    BATCH_SHELF_LIFE_MONTHS = int(os.environ.get("BATCH_SHELF_LIFE_MONTHS", "24"))
    EXPIRY_WARNING_DAYS = int(os.environ.get("EXPIRY_WARNING_DAYS", "30"))

    # --- Online payments (Razorpay, TEST MODE ONLY) --------------------------
    # Put the test keys from the Razorpay dashboard (Test Mode) in .env.
    # Live keys (rzp_live_...) are refused, so no real money can move.
    RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
    RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
    # GST added on top of the order value on the payment page (percent).
    PAYMENT_TAX_PERCENT = os.environ.get("PAYMENT_TAX_PERCENT", "18")

    # --- Login attempt protection -------------------------------------------
    MAX_LOGIN_ATTEMPTS = int(os.environ.get("MAX_LOGIN_ATTEMPTS", "5"))
    LOGIN_LOCKOUT_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_MINUTES", "15"))

    # --- Password reset -----------------------------------------------------
    RESET_TOKEN_MAX_AGE = int(os.environ.get("RESET_TOKEN_MAX_AGE", "1800"))  # 30 min

    # --- SMTP (optional) ----------------------------------------------------
    # Reset e-mails are sent only when MAIL_SERVER is set.
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
    MAIL_USE_TLS = _as_bool(os.environ.get("MAIL_USE_TLS"), default=True)
    MAIL_USE_SSL = _as_bool(os.environ.get("MAIL_USE_SSL"))
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", "") or MAIL_USERNAME

    # Limit request bodies (forms only) to 1 MB.
    MAX_CONTENT_LENGTH = 1 * 1024 * 1024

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
#
# Which settings file: ".env" (local MySQL) unless COATWISE_ENV_FILE names
# another one, e.g. ".env.tidb" for TiDB Cloud. On a cloud host there is no
# such file: every setting comes from the host's environment variables.
ENV_FILE = os.environ.get("COATWISE_ENV_FILE", ".env")
load_dotenv(os.path.join(BASE_DIR, ENV_FILE), override=True)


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
    # TLS (required by TiDB Cloud). DB_SSL_CA: path of a CA certificate file.
    # DB_SSL=true without DB_SSL_CA uses the certifi CA bundle (works on Linux
    # hosts). The server certificate and host name are always verified.
    DB_SSL = _as_bool(os.environ.get("DB_SSL"))
    DB_SSL_CA = os.environ.get("DB_SSL_CA", "")
    # Time zone of every database session, e.g. "+05:30" (IST) for TiDB Cloud,
    # which runs in UTC. Empty: the server's own (local MySQL is already IST).
    DB_TIME_ZONE = os.environ.get("DB_TIME_ZONE", "")

    # --- Reverse proxy ---------------------------------------------------------
    # Number of proxies in front of the app on a cloud host (0 = none, local).
    # Lets the app see the visitor's real IP (login lockout) and https scheme.
    PROXY_FIX_HOPS = int(os.environ.get("PROXY_FIX_HOPS", "0"))

    # --- Cloud hosting safety ------------------------------------------------------
    # Where uploaded photos and attachments are kept: "disk" (the uploads folder,
    # fine locally) or "database" (the stored_files table; needed on a host whose
    # disk is wiped on every restart, such as Render's free plan).
    FILE_STORAGE = os.environ.get("FILE_STORAGE", "disk").strip().lower()
    # true: Reset Business Data deletes nothing until a verified backup has been
    # downloaded (a backup kept only on the server's disk can be lost there).
    RESET_REQUIRE_BACKUP_DOWNLOAD = _as_bool(os.environ.get("RESET_REQUIRE_BACKUP_DOWNLOAD"))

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
    # A completed batch expires its product's shelf life after its manufacturing
    # date; this is the shelf life of a product with none set and no category
    # default (the manufacturer can change the date on the batch page). It shows
    # "Expiring soon" this many days before. Expired batches are not sold.
    BATCH_SHELF_LIFE_MONTHS = int(os.environ.get("BATCH_SHELF_LIFE_MONTHS", "24"))
    EXPIRY_WARNING_DAYS = int(os.environ.get("EXPIRY_WARNING_DAYS", "30"))

    # --- Payments (DEMO / SIMULATED: no gateway, no keys, no real money) ------
    # GST added on top of the order value on the payment page (percent).
    PAYMENT_TAX_PERCENT = os.environ.get("PAYMENT_TAX_PERCENT", "18")

    # --- Login attempt protection -------------------------------------------
    MAX_LOGIN_ATTEMPTS = int(os.environ.get("MAX_LOGIN_ATTEMPTS", "5"))
    LOGIN_LOCKOUT_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_MINUTES", "15"))

    # --- Password reset -----------------------------------------------------
    RESET_TOKEN_MAX_AGE = int(os.environ.get("RESET_TOKEN_MAX_AGE", "1800"))  # 30 min
    # Forgot-password request limits, counted per app worker in memory (no
    # database table): at most this many reset e-mails per email address, and
    # this many requests per visitor IP, within the window.
    RESET_REQUEST_WINDOW_MINUTES = int(os.environ.get("RESET_REQUEST_WINDOW_MINUTES", "15"))
    RESET_REQUESTS_PER_EMAIL = int(os.environ.get("RESET_REQUESTS_PER_EMAIL", "3"))
    RESET_REQUESTS_PER_IP = int(os.environ.get("RESET_REQUESTS_PER_IP", "10"))

    # --- E-mail provider ----------------------------------------------------
    # "smtp" (default; e.g. Gmail for local development) or "brevo" (Brevo's
    # transactional e-mail API over HTTPS port 443, for hosts such as Render's
    # free plan that block outbound SMTP ports).
    MAIL_PROVIDER = (os.environ.get("MAIL_PROVIDER") or "").strip().lower() or "smtp"
    # Brevo API key (only for MAIL_PROVIDER=brevo). The sender is
    # MAIL_DEFAULT_SENDER, which must be a sender verified in Brevo.
    BREVO_API_KEY = (os.environ.get("BREVO_API_KEY") or "").strip()

    # --- SMTP (optional) ----------------------------------------------------
    # With MAIL_PROVIDER=smtp, reset e-mails are sent only when MAIL_SERVER is set.
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "")
    # An empty (or blank) value, e.g. a key created on the host without one,
    # uses the default instead of stopping the app (port) or turning TLS off.
    MAIL_PORT = int((os.environ.get("MAIL_PORT") or "").strip() or "587")
    MAIL_USE_TLS = _as_bool((os.environ.get("MAIL_USE_TLS") or "").strip() or None, default=True)
    MAIL_USE_SSL = _as_bool(os.environ.get("MAIL_USE_SSL"))
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", "") or MAIL_USERNAME
    # Display name on reset e-mails (both providers). Empty uses "CoatWise";
    # a name inside MAIL_DEFAULT_SENDER is replaced by this one.
    MAIL_SENDER_NAME = (os.environ.get("MAIL_SENDER_NAME") or "").strip() or "CoatWise"

    # Limit request bodies (forms only) to 1 MB.
    MAX_CONTENT_LENGTH = 1 * 1024 * 1024

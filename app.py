"""CoatWise - Smart Paint Manufacturing & Supply Chain Management.

Phase 1: authentication, registration and role-based access control.
Phase 2: role-based dashboards, admin user management and user profiles.
Phase 3: product, formulation and raw material management (+ REST API).
Phase 4: production, inventory and cost management (+ REST API).
Phase 5: quality control and Digital Product Passports (+ REST API).
Phase 6: order management, stock reservation and dispatch (+ REST API).

Run:            flask --app app run --debug
Create tables:  flask --app app init-db
Create admin:   flask --app app create-admin
Demo data:      flask --app app seed-demo   (remove with: flask --app app remove-demo)
"""
import os

import click
import pymysql
from flask import Flask, flash, g, jsonify, redirect, render_template, request, url_for
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.security import generate_password_hash

from config import Config
from modules.catalog_common import expiry_state, fmt_money, fmt_quantity, stock_state
from modules.quality import fmt_measure
from database import db
from modules.authentication import auth_bp, login_manager
from modules.registration import clean_email, clean_phone, password_problem, registration_bp
from modules.role_management import (
    ROLE_ADMIN,
    ROLE_LABELS,
    STATUS_APPROVED,
    dashboards_bp,
    role_label,
)
from modules.costs import costs_bp
from modules.data_reset import data_reset_bp
from modules.formulations import formulations_bp
from modules.inventory import inventory_bp
from modules.manufacturer_api import api_bp
from modules.manufacturing_overview import manufacturing_overview_bp
from modules.order_views import orders_bp
from modules.orders_api import orders_api_bp
from modules.packaging import packaging_bp
from modules.passports import passports_bp
from modules.receivables import receivables_bp
from modules.payment_views import payments_bp
from modules.returns import returns_bp
from modules.refunds import refunds_bp
from modules.manufacturer_profit import manufacturer_profit_bp
from modules.operating_expenses import operating_expenses_bp
from modules.production import production_bp
from modules.production_api import production_api_bp
from modules.products import products_bp
from modules.profile import profile_bp
from modules.quality import quality_bp
from modules.quality_api import quality_api_bp
from modules.quality_overview import quality_overview_bp
from modules.raw_materials import raw_materials_bp
from modules.report_views import reports_bp
from modules.user_management import pending_count, user_management_bp
from modules import reviews
from modules.notifications import bell as notification_bell, notifications_bp
from modules.reviews import reviews_bp
from modules.support import open_count as open_support_tickets, support_bp
from modules.workspace import sidebar_nav

csrf = CSRFProtect()


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)

    if not app.config.get("SECRET_KEY"):
        raise RuntimeError(
            "SECRET_KEY is not set. Copy .env.example to .env and set SECRET_KEY "
            'to a long random value (python -c "import secrets; '
            'print(secrets.token_hex(32))").'
        )

    # A cloud deployment is recognised by any one of these signals, so forgetting
    # one setting cannot switch the check off: RENDER is set by Render on every
    # service; the others are the cloud settings documented in the README.
    cloud = (os.environ.get("RENDER", "").strip().lower() not in ("", "0", "false", "no")
             or app.config.get("PROXY_FIX_HOPS")
             or app.config.get("DB_SSL")
             or app.config.get("FILE_STORAGE") == "database")
    if cloud:
        # On a cloud host the database settings must come from its environment:
        # never fall back to the local defaults (127.0.0.1, root, coatwise_db).
        # Only the names of missing settings are reported, never any value.
        missing = [k for k in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
                   if not os.environ.get(k) and not (test_config or {}).get(k)]
        if missing:
            raise RuntimeError(f"{', '.join(missing)} not set. On the cloud host, set the "
                               "database settings as environment variables.")
        # Password reset needs these, but the rest of the site does not, so a
        # missing one is a warning, never a reason to stop the app starting.
        if not app.config.get("APP_BASE_URL"):
            app.logger.warning(
                "APP_BASE_URL is not set: password-reset links will use the address "
                "of the incoming request. Set it to the site's public https address.")
        if app.config.get("MAIL_PROVIDER") == "brevo":
            for key in ("BREVO_API_KEY", "MAIL_DEFAULT_SENDER"):
                if not app.config.get(key):
                    app.logger.warning(
                        "%s is not set: password-reset e-mails cannot be sent "
                        "through Brevo.", key)
        elif not app.config.get("MAIL_SERVER"):
            app.logger.warning(
                "MAIL_SERVER is not set: password-reset e-mails cannot be sent. "
                "Set the MAIL_* environment variables.")
    if app.config.get("MAIL_PROVIDER") not in ("smtp", "brevo"):
        app.logger.warning(
            "MAIL_PROVIDER must be smtp or brevo: password-reset e-mails cannot be sent.")
    # Read by the password reset: on a cloud host reset links are never logged.
    app.config["IS_CLOUD"] = bool(cloud)

    if app.config.get("PROXY_FIX_HOPS"):
        # Behind a cloud host's proxy: take the visitor's IP and https scheme
        # from the X-Forwarded-* headers that proxy sets.
        from werkzeug.middleware.proxy_fix import ProxyFix

        hops = app.config["PROXY_FIX_HOPS"]
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)

    db.init_app(app)
    csrf.init_app(app)
    login_manager.init_app(app)

    app.register_blueprint(auth_bp)
    app.register_blueprint(registration_bp)
    app.register_blueprint(dashboards_bp)
    app.register_blueprint(user_management_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(raw_materials_bp)
    app.register_blueprint(formulations_bp)
    app.register_blueprint(manufacturing_overview_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(production_bp)
    app.register_blueprint(packaging_bp)
    app.register_blueprint(inventory_bp)
    app.register_blueprint(costs_bp)
    app.register_blueprint(production_api_bp)
    app.register_blueprint(quality_bp)
    app.register_blueprint(passports_bp)
    app.register_blueprint(quality_overview_bp)
    app.register_blueprint(quality_api_bp)
    app.register_blueprint(orders_bp)
    app.register_blueprint(orders_api_bp)
    app.register_blueprint(data_reset_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(payments_bp)
    app.register_blueprint(receivables_bp)
    app.register_blueprint(returns_bp)
    app.register_blueprint(refunds_bp)
    app.register_blueprint(manufacturer_profit_bp)
    app.register_blueprint(operating_expenses_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(reviews_bp)
    app.register_blueprint(support_bp)

    app.jinja_env.filters["role_label"] = role_label
    app.jinja_env.filters["qty"] = fmt_quantity
    app.jinja_env.filters["money"] = fmt_money
    app.jinja_env.filters["measure"] = fmt_measure
    app.jinja_env.globals["sidebar_nav"] = sidebar_nav
    app.jinja_env.globals["stock_state"] = stock_state
    app.jinja_env.globals["expiry_state"] = expiry_state
    app.jinja_env.globals["pending_approvals"] = pending_count
    app.jinja_env.globals["notification_bell"] = notification_bell
    app.jinja_env.globals["open_support_tickets"] = open_support_tickets
    app.jinja_env.globals["ratings_for"] = reviews.ratings_for
    app.jinja_env.globals["rating_of"] = reviews.rating_of
    app.jinja_env.globals["reviews_of"] = reviews.reviews_of
    app.jinja_env.globals["reviewed_products"] = reviews.reviewed_products

    @app.context_processor
    def inject_globals():
        return {"ROLE_LABELS": ROLE_LABELS}

    _register_security_headers(app)
    _register_error_handlers(app)
    _register_commands(app)
    return app


def _register_security_headers(app):
    csp = (
        "default-src 'self'; "
        "script-src 'self' https://cdn.jsdelivr.net; "
        "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'self'"
    )

    @app.after_request
    def set_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy", csp)
        # Pages are never cached, so the Back button cannot reveal a dashboard
        # after logout.
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response


def _register_error_handlers(app):
    @app.errorhandler(CSRFError)
    def handle_csrf_error(_error):
        if request.path.startswith("/api/"):
            return jsonify({
                "success": False,
                "error": {"message": "Missing or invalid CSRF token. Send it in "
                                     "the X-CSRFToken header (GET /api/csrf-token)."},
            }), 400
        flash("Your session has expired. Please submit the form again.", "warning")
        target = request.referrer if _is_same_site(request.referrer) else None
        return redirect(target or url_for("auth.login"))

    @app.errorhandler(403)
    def forbidden(_error):
        return (
            render_template(
                "error.html",
                code=403,
                title="Access denied",
                message="You do not have permission to view this page.",
            ),
            403,
        )

    @app.errorhandler(404)
    def not_found(_error):
        return (
            render_template(
                "error.html",
                code=404,
                title="Page not found",
                message="The page you are looking for does not exist.",
            ),
            404,
        )

    # MySQL unreachable (server stopped, wrong password in .env, ...): show a
    # clear message instead of a crash page. Error codes: 1045 access denied,
    # 2003 cannot connect, 2006/2013 connection lost.
    @app.errorhandler(pymysql.err.OperationalError)
    def database_unavailable(error):
        app.logger.error("Database unavailable: %s", error)
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": {
                "message": "The database is not available. Please try again shortly."}}), 503
        # The page must not look up the signed-in user: that needs the database too.
        g._login_user = login_manager.anonymous_user()
        code = error.args[0] if error.args else None
        detail = (
            "CoatWise could not sign in to MySQL: the database password in the .env "
            "file does not match. Update DB_PASSWORD and restart the application."
            if code == 1045 else
            "CoatWise cannot reach the MySQL database. Check that the MySQL84 "
            "service is running (Windows Services), then try again."
        )
        return render_template("error.html", code=503, title="Database unavailable",
                               message=detail), 503

    def _is_same_site(url):
        return bool(url) and url.startswith(request.host_url)


def _register_commands(app):
    @app.cli.command("init-db")
    def init_db_command():
        """Create the database and its tables."""
        db.init_db()
        click.echo(f"Database '{app.config['DB_NAME']}' is ready.")

    @app.cli.command("seed-demo")
    def seed_demo_command():
        """Add demo accounts with sample paints, production, quality tests and passports."""
        from modules import demo_data

        click.echo(f"Adding demo data to '{app.config['DB_NAME']}'...")
        try:
            if demo_data.demo_user_ids() and not demo_data.has_orders():
                # Demo data from before Phase 6: add only its orders.
                demo_data.seed_orders(demo_data.demo_client_factory(app), log=click.echo)
            else:
                demo_data.seed(demo_data.demo_client_factory(app), log=click.echo)
        except demo_data.DemoError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo("Demo data is ready. Sign in with:")
        for role, email, password in demo_data.sign_in_details():
            click.echo(f"  {role:<13} {email:<32} password {password}")

    @app.cli.command("remove-demo")
    def remove_demo_command():
        """Delete the demo accounts and everything recorded for them."""
        from modules import demo_data

        if not demo_data.remove(log=click.echo):
            click.echo("There are no demo accounts.")

    @app.cli.command("restore-backup")
    @click.argument("backup_file", type=click.Path(exists=True, dir_okay=False))
    @click.option("--business-only", is_flag=True,
                  help="Restore only business data; keep today's accounts, sign-in "
                       "records and activity history.")
    @click.confirmation_option(
        prompt="This replaces the current data with the backup. Continue?"
    )
    def restore_backup_command(backup_file, business_only):
        """Restore the data from a backup taken by Reset Business Data."""
        from modules import data_reset

        try:
            tables = data_reset.business_tables() if business_only else None
            restored = data_reset.restore_backup(backup_file, tables)
        except data_reset.BackupError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Restored {sum(restored.values())} records in {len(restored)} tables.")

    @app.cli.command("create-admin")
    @click.option("--full-name", prompt="Full name")
    @click.option("--email", prompt="Email address")
    @click.option("--phone", prompt="Phone number")
    @click.option("--company-name", prompt="Company name", default="CoatWise")
    @click.option(
        "--company-address", prompt="Company address", default="Head Office"
    )
    @click.option(
        "--password", prompt=True, hide_input=True, confirmation_prompt=True
    )
    def create_admin_command(
        full_name, email, phone, company_name, company_address, password
    ):
        """Create an approved Admin account (the only way to create one)."""
        clean = clean_email(email)
        if clean is None:
            raise click.ClickException("That is not a valid email address.")
        phone_clean = clean_phone(phone)
        if phone_clean is None:
            raise click.ClickException(
                "That is not a valid phone number (10 to 15 digits)."
            )
        if not full_name.strip():
            raise click.ClickException("Full name is required.")
        problem = password_problem(password)
        if problem:
            raise click.ClickException(problem)
        if db.query_one("SELECT id FROM users WHERE email = %s", (clean,)):
            raise click.ClickException("An account with this email already exists.")

        db.execute(
            "INSERT INTO users (full_name, company_name, email, phone, "
            "company_address, password_hash, role, account_status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                full_name.strip()[:120],
                company_name.strip()[:150],
                clean,
                phone_clean,
                company_address.strip()[:500],
                generate_password_hash(password),
                ROLE_ADMIN,
                STATUS_APPROVED,
            ),
        )
        click.echo(f"Admin account created for {clean}.")


# `flask --app app ...` and `python app.py` both use this instance. Tests call
# create_app() themselves with their own configuration.
if __name__ == "__main__":
    create_app().run(debug=True)

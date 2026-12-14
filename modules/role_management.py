"""Roles, account statuses, role-based route protection and the dashboards."""
from functools import wraps

from flask import Blueprint, abort, redirect, render_template, url_for
from flask_login import current_user, login_required

# --- Roles -------------------------------------------------------------------
ROLE_MANUFACTURER = "MANUFACTURER"
ROLE_DISTRIBUTOR = "DISTRIBUTOR"
ROLE_DEALER = "DEALER"
ROLE_ADMIN = "ADMIN"

# Roles a member of the public may register for / an admin may assign.
BUSINESS_ROLES = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER)
ALL_ROLES = BUSINESS_ROLES + (ROLE_ADMIN,)

ROLE_LABELS = {
    ROLE_MANUFACTURER: "Manufacturer",
    ROLE_DISTRIBUTOR: "Distributor",
    ROLE_DEALER: "Dealer",
    ROLE_ADMIN: "Admin",
}

# --- Account statuses ----------------------------------------------------------
STATUS_PENDING = "PENDING"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_INACTIVE = "INACTIVE"

# --- Dashboards ----------------------------------------------------------------
DASHBOARD_ENDPOINTS = {
    ROLE_MANUFACTURER: "dashboards.manufacturer_dashboard",
    ROLE_DISTRIBUTOR: "dashboards.distributor_dashboard",
    ROLE_DEALER: "dashboards.dealer_dashboard",
    ROLE_ADMIN: "dashboards.admin_dashboard",
}


def normalize_role(value):
    """Turn form input such as 'manufacturer' into 'MANUFACTURER' (or None)."""
    role = (value or "").strip().upper()
    return role if role in ALL_ROLES else None


def role_label(role):
    return ROLE_LABELS.get(role, role)


def dashboard_url_for(role):
    return url_for(DASHBOARD_ENDPOINTS[role])


def role_required(*allowed_roles):
    """Allow a route only for signed-in users holding one of ``allowed_roles``.

    Anonymous visitors are sent to the login page; signed-in users with the
    wrong role receive 403 Forbidden. The role comes from the database record
    loaded for this request, never from anything the browser sends.
    """

    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user.role not in allowed_roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


# --- Dashboard routes ----------------------------------------------------------
dashboards_bp = Blueprint("dashboards", __name__)


@dashboards_bp.route("/dashboard")
@login_required
def my_dashboard():
    return redirect(dashboard_url_for(current_user.role))


@dashboards_bp.route("/dashboard/manufacturer")
@role_required(ROLE_MANUFACTURER)
def manufacturer_dashboard():
    return _business_dashboard("dashboards/manufacturer_dashboard.html")


@dashboards_bp.route("/dashboard/distributor")
@role_required(ROLE_DISTRIBUTOR)
def distributor_dashboard():
    return _business_dashboard("dashboards/distributor_dashboard.html")


@dashboards_bp.route("/dashboard/dealer")
@role_required(ROLE_DEALER)
def dealer_dashboard():
    return _business_dashboard("dashboards/dealer_dashboard.html")


def _business_dashboard(template):
    from modules.activity import recent_for_user
    from modules.workspace import dashboard_context

    return render_template(
        template,
        activities=recent_for_user(current_user.id, current_user.created_at),
        **dashboard_context(current_user.role),
    )


@dashboards_bp.route("/dashboard/admin")
@role_required(ROLE_ADMIN)
def admin_dashboard():
    from modules.activity import recent_account_events
    from modules.user_management import (
        pending_users,
        recent_registrations,
        role_counts,
        status_counts,
    )

    return render_template(
        "dashboards/admin_dashboard.html",
        counts=status_counts(),
        role_counts=role_counts(),
        pending_users=pending_users(),
        recent_registrations=recent_registrations(),
        account_events=recent_account_events(),
    )

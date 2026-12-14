"""Admin-only user management: review, approve, reject, activate, deactivate
and assign business roles."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import execute, query_all, query_one
from modules.activity import (
    ACTION_ACTIVATED,
    ACTION_APPROVED,
    ACTION_DEACTIVATED,
    ACTION_REJECTED,
    ACTION_ROLE_CHANGED,
    log_activity,
    recent_for_user,
)
from modules.role_management import (
    BUSINESS_ROLES,
    ROLE_ADMIN,
    ROLE_LABELS,
    STATUS_APPROVED,
    STATUS_INACTIVE,
    STATUS_PENDING,
    STATUS_REJECTED,
    normalize_role,
    role_label,
    role_required,
)

user_management_bp = Blueprint("user_management", __name__, url_prefix="/admin")

ALL_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_INACTIVE)

_USER_COLUMNS = (
    "id, full_name, company_name, email, phone, company_address, role, "
    "account_status, created_at, updated_at"
)

# action -> (statuses it may be applied from, resulting status, confirmation)
STATUS_ACTIONS = {
    "approve": (
        (STATUS_PENDING, STATUS_REJECTED),
        STATUS_APPROVED,
        "has been approved.",
    ),
    "reject": ((STATUS_PENDING,), STATUS_REJECTED, "has been rejected."),
    "activate": ((STATUS_INACTIVE,), STATUS_APPROVED, "has been activated."),
    "deactivate": ((STATUS_APPROVED,), STATUS_INACTIVE, "has been deactivated."),
}

ACTION_FOR_STATUS_CHANGE = {
    "approve": ACTION_APPROVED,
    "reject": ACTION_REJECTED,
    "activate": ACTION_ACTIVATED,
    "deactivate": ACTION_DEACTIVATED,
}

SEARCH_MAX_LENGTH = 100


def status_counts():
    """Number of non-admin users in each account status."""
    counts = dict.fromkeys(ALL_STATUSES, 0)
    rows = query_all(
        "SELECT account_status, COUNT(*) AS n FROM users "
        "WHERE role <> %s GROUP BY account_status",
        (ROLE_ADMIN,),
    )
    for row in rows:
        counts[row["account_status"]] = row["n"]
    counts["TOTAL"] = sum(counts.values())
    return counts


def role_counts():
    """Number of registered users in each business role (any status)."""
    counts = dict.fromkeys(BUSINESS_ROLES, 0)
    rows = query_all(
        "SELECT role, COUNT(*) AS n FROM users WHERE role <> %s GROUP BY role",
        (ROLE_ADMIN,),
    )
    for row in rows:
        counts[row["role"]] = row["n"]
    return counts


def pending_count():
    return query_one(
        "SELECT COUNT(*) AS n FROM users WHERE role <> %s AND account_status = %s",
        (ROLE_ADMIN, STATUS_PENDING),
    )["n"]


def pending_users(limit=5):
    """Oldest registrations still waiting for a decision."""
    return query_all(
        f"SELECT {_USER_COLUMNS} FROM users WHERE role <> %s AND account_status = %s "
        "ORDER BY created_at, id LIMIT %s",
        (ROLE_ADMIN, STATUS_PENDING, limit),
    )


def recent_registrations(limit=6):
    return query_all(
        f"SELECT {_USER_COLUMNS} FROM users WHERE role <> %s "
        "ORDER BY created_at DESC, id DESC LIMIT %s",
        (ROLE_ADMIN, limit),
    )


def _like_pattern(text):
    """``text`` as a LIKE pattern, with its own wildcards taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _get_managed_user(user_id):
    """Fetch a regular (non-admin) user or answer 404."""
    user = query_one(
        f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s AND role <> %s",
        (user_id, ROLE_ADMIN),
    )
    if user is None:
        abort(404)
    return user


def _list_filters(source, prefix=""):
    """Read the status / role / search filters from a query string or form."""
    status = (source.get(prefix + "status") or "").upper()
    role = normalize_role(source.get(prefix + "role"))
    return {
        "status": status if status in ALL_STATUSES else "",
        "role": role if role in BUSINESS_ROLES else "",
        "q": (source.get(prefix + "q") or "").strip()[:SEARCH_MAX_LENGTH],
    }


def _back_to_list(user_id=None):
    """Return to the page the action was started from, keeping its filters."""
    return_to = request.form.get("return_to")
    if return_to == "dashboard":
        return redirect(url_for("dashboards.admin_dashboard"))
    if return_to == "detail" and user_id is not None:
        return redirect(url_for("user_management.user_detail", user_id=user_id))
    filters = {k: v for k, v in _list_filters(request.form, "return_").items() if v}
    return redirect(url_for("user_management.users", **filters))


@user_management_bp.route("/users")
@role_required(ROLE_ADMIN)
def users():
    filters = _list_filters(request.args)

    sql = f"SELECT {_USER_COLUMNS} FROM users WHERE role <> %s"
    params = [ROLE_ADMIN]
    if filters["status"]:
        sql += " AND account_status = %s"
        params.append(filters["status"])
    if filters["role"]:
        sql += " AND role = %s"
        params.append(filters["role"])
    if filters["q"]:
        sql += (
            " AND (full_name LIKE %s OR email LIKE %s "
            "OR company_name LIKE %s OR role LIKE %s)"
        )
        params.extend([_like_pattern(filters["q"])] * 4)
    sql += " ORDER BY created_at DESC, id DESC"

    return render_template(
        "admin/user_management.html",
        users=query_all(sql, params),
        counts=status_counts(),
        status_filter=filters["status"],
        role_filter=filters["role"],
        q=filters["q"],
        business_roles=BUSINESS_ROLES,
        role_labels=ROLE_LABELS,
    )


@user_management_bp.route("/users/<int:user_id>")
@role_required(ROLE_ADMIN)
def user_detail(user_id):
    user = _get_managed_user(user_id)
    return render_template(
        "admin/user_detail.html",
        user=user,
        activities=recent_for_user(user["id"], user["created_at"]),
        business_roles=BUSINESS_ROLES,
        role_labels=ROLE_LABELS,
    )


@user_management_bp.route("/users/<int:user_id>/<any(approve, reject, activate, deactivate):action>", methods=["POST"])
@role_required(ROLE_ADMIN)
def change_status(user_id, action):
    user = _get_managed_user(user_id)
    allowed_from, new_status, confirmation = STATUS_ACTIONS[action]

    # The WHERE clause re-checks the rules, so a stale page or a crafted
    # request can never apply an action that is not valid for the account.
    placeholders = ", ".join(["%s"] * len(allowed_from))
    affected, _ = execute(
        "UPDATE users SET account_status = %s "
        f"WHERE id = %s AND role <> %s AND account_status IN ({placeholders})",
        (new_status, user_id, ROLE_ADMIN, *allowed_from),
    )
    if affected:
        log_activity(user_id, ACTION_FOR_STATUS_CHANGE[action], actor_id=current_user.id)
        flash(f"{user['full_name']} {confirmation}", "success")
    else:
        flash(
            f"Cannot {action} {user['full_name']}: the account is currently "
            f"{user['account_status'].title()}.",
            "warning",
        )
    return _back_to_list(user_id)


@user_management_bp.route("/users/<int:user_id>/role", methods=["POST"])
@role_required(ROLE_ADMIN)
def assign_role(user_id):
    user = _get_managed_user(user_id)
    new_role = normalize_role(request.form.get("role"))

    # Only the three business roles may be assigned - never ADMIN.
    if new_role not in BUSINESS_ROLES:
        flash("Only Manufacturer, Distributor or Dealer can be assigned.", "danger")
        return _back_to_list(user_id)

    affected, _ = execute(
        "UPDATE users SET role = %s WHERE id = %s AND role <> %s",
        (new_role, user_id, ROLE_ADMIN),
    )
    if affected:
        log_activity(
            user_id,
            ACTION_ROLE_CHANGED,
            f"{role_label(user['role'])} to {role_label(new_role)}",
            actor_id=current_user.id,
        )
    flash(f"{user['full_name']} is now assigned the role {role_label(new_role)}.", "success")
    return _back_to_list(user_id)

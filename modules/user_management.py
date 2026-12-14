"""Admin-only user management: review, approve, reject, activate, deactivate
and assign business roles."""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from database.db import execute, query_all, query_one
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


def _get_managed_user(user_id):
    """Fetch a regular (non-admin) user or answer 404."""
    user = query_one(
        f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s AND role <> %s",
        (user_id, ROLE_ADMIN),
    )
    if user is None:
        abort(404)
    return user


def _back_to_list():
    status = (request.form.get("return_status") or "").upper()
    if status in ALL_STATUSES:
        return redirect(url_for("user_management.users", status=status))
    return redirect(url_for("user_management.users"))


@user_management_bp.route("/users")
@role_required(ROLE_ADMIN)
def users():
    status_filter = (request.args.get("status") or "").upper()
    if status_filter not in ALL_STATUSES:
        status_filter = ""

    sql = f"SELECT {_USER_COLUMNS} FROM users WHERE role <> %s"
    params = [ROLE_ADMIN]
    if status_filter:
        sql += " AND account_status = %s"
        params.append(status_filter)
    sql += " ORDER BY created_at DESC, id DESC"

    return render_template(
        "admin/user_management.html",
        users=query_all(sql, params),
        counts=status_counts(),
        status_filter=status_filter,
        business_roles=BUSINESS_ROLES,
        role_labels=ROLE_LABELS,
    )


@user_management_bp.route("/users/<int:user_id>")
@role_required(ROLE_ADMIN)
def user_detail(user_id):
    return render_template(
        "admin/user_detail.html",
        user=_get_managed_user(user_id),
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
        flash(f"{user['full_name']} {confirmation}", "success")
    else:
        flash(
            f"Cannot {action} {user['full_name']}: the account is currently "
            f"{user['account_status'].title()}.",
            "warning",
        )
    return _back_to_list()


@user_management_bp.route("/users/<int:user_id>/role", methods=["POST"])
@role_required(ROLE_ADMIN)
def assign_role(user_id):
    user = _get_managed_user(user_id)
    new_role = normalize_role(request.form.get("role"))

    # Only the three business roles may be assigned - never ADMIN.
    if new_role not in BUSINESS_ROLES:
        flash("Only Manufacturer, Distributor or Dealer can be assigned.", "danger")
        return _back_to_list()

    execute(
        "UPDATE users SET role = %s WHERE id = %s AND role <> %s",
        (new_role, user_id, ROLE_ADMIN),
    )
    flash(f"{user['full_name']} is now assigned the role {role_label(new_role)}.", "success")
    return _back_to_list()

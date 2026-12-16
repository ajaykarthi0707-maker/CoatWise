"""Account activity log, shown as "Recent activity" on the dashboards.

Only real events are recorded here; nothing is invented for display.
"""
from database.db import execute, query_all
from modules.role_management import ROLE_ADMIN

ACTION_REGISTERED = "REGISTERED"  # derived from users.created_at, never stored
ACTION_LOGIN = "LOGIN"
ACTION_APPROVED = "APPROVED"
ACTION_REJECTED = "REJECTED"
ACTION_ACTIVATED = "ACTIVATED"
ACTION_DEACTIVATED = "DEACTIVATED"
ACTION_ROLE_CHANGED = "ROLE_CHANGED"
ACTION_PROFILE_UPDATED = "PROFILE_UPDATED"
ACTION_PASSWORD_CHANGED = "PASSWORD_CHANGED"

# action -> (label, Bootstrap icon)
ACTIVITY_LABELS = {
    ACTION_REGISTERED: ("Account registered", "person-plus"),
    ACTION_LOGIN: ("Signed in", "box-arrow-in-right"),
    ACTION_APPROVED: ("Account approved by the administrator", "check-circle"),
    ACTION_REJECTED: ("Registration rejected by the administrator", "x-circle"),
    ACTION_ACTIVATED: ("Account activated by the administrator", "play-circle"),
    ACTION_DEACTIVATED: ("Account deactivated by the administrator", "pause-circle"),
    ACTION_ROLE_CHANGED: ("Role changed by the administrator", "arrow-left-right"),
    ACTION_PROFILE_UPDATED: ("Profile updated", "pencil-square"),
    ACTION_PASSWORD_CHANGED: ("Password changed", "key"),
    "DATA_RESET": ("Business data reset by the administrator", "arrow-counterclockwise"),
    "PAYMENT_MADE": ("Payment made", "credit-card"),
    "PAYMENT_RECEIVED": ("Payment received", "cash-coin"),
    "PAYMENT_REFUNDED": ("Payment refunded", "arrow-return-left"),
}


def log_activity(user_id, action, detail=None, actor_id=None):
    execute(
        "INSERT INTO activity_log (user_id, actor_id, action, detail) "
        "VALUES (%s, %s, %s, %s)",
        (user_id, actor_id, action, detail[:255] if detail else None),
    )


def _present(row):
    label, icon = ACTIVITY_LABELS.get(row["action"], (row["action"].title(), "dot"))
    return {**row, "label": label, "icon": icon}


def recent_for_user(user_id, registered_at, limit=6):
    """Latest events for one account, newest first.

    The registration itself comes from the user record, so accounts created
    before this table existed still show when they joined.
    """
    rows = query_all(
        "SELECT action, detail, created_at FROM activity_log "
        "WHERE user_id = %s ORDER BY created_at DESC, id DESC LIMIT %s",
        (user_id, limit),
    )
    items = [_present(row) for row in rows]
    if len(items) < limit and registered_at is not None:
        items.append(
            _present(
                {"action": ACTION_REGISTERED, "detail": None, "created_at": registered_at}
            )
        )
    return items


def recent_account_events(limit=8):
    """Latest account decisions and changes across all business users (Admin view)."""
    rows = query_all(
        "SELECT a.action, a.detail, a.created_at, u.id AS user_id, "
        "u.full_name, u.company_name "
        "FROM activity_log a JOIN users u ON u.id = a.user_id "
        "WHERE a.action <> %s AND u.role <> %s "
        "ORDER BY a.created_at DESC, a.id DESC LIMIT %s",
        (ACTION_LOGIN, ROLE_ADMIN, limit),
    )
    return [_present(row) for row in rows]

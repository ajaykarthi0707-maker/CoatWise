"""
CoatWise - Notification Centre.

Every signed-in user has their own list of notifications. Business events
(orders, payments, returns, cancellation requests, support replies) add one
with ``notify()`` inside the same database transaction as the event, so a
notification exists exactly when the event happened.

Stock and expiry alerts are not events but conditions; ``sync_alerts()``
checks them and adds one notification per condition. Each alert has a
``dedupe_key`` (one per user), so it is not repeated while the condition
still applies; when the condition clears, the key is released so a later
recurrence alerts again. History is never deleted.
"""

import time
from datetime import date, timedelta

from flask import (Blueprint, abort, current_app, flash, redirect, render_template,
                   request, session, url_for)
from flask_login import current_user, login_required

from database.db import execute, query_all, query_one
from modules.role_management import (ROLE_ADMIN, ROLE_DEALER, ROLE_DISTRIBUTOR,
                                     ROLE_MANUFACTURER)

notifications_bp = Blueprint("notifications", __name__)

PER_PAGE = 20
SYNC_EVERY = 300  # seconds between automatic stock/expiry checks for one session
LOW_STOCK_PACKS = 5  # a dealer's product is "low" at or below this many free packs

# kind -> Bootstrap icon
ICONS = {
    "ORDER_NEW": "bag-plus", "ORDER_CONFIRMED": "check2-circle", "ORDER_REJECTED": "x-circle",
    "ORDER_DISPATCHED": "truck", "ORDER_DELIVERED": "house-check", "ORDER_CANCELLED": "slash-circle",
    "CANCEL_REQUEST": "question-circle", "CANCEL_DECISION": "clipboard-check",
    "PAYMENT_SUCCESS": "credit-card-2-front", "PAYMENT_RECEIVED": "cash-coin",
    "PAYMENT_FAILED": "exclamation-octagon", "REFUND": "arrow-counterclockwise",
    "RETURN_REQUEST": "box-arrow-in-left", "RETURN_UPDATE": "box-seam",
    "LOW_STOCK": "exclamation-triangle", "EXPIRY": "calendar-x",
    "SUPPORT": "life-preserver", "REVIEW": "star",
}
FILTERS = {"": "All", "unread": "Unread", "read": "Read"}


# --- Writing --------------------------------------------------------------------------------
def notify(user_id, kind, title, message=None, link=None, dedupe_key=None):
    """Add a notification for one user. With a dedupe_key it is added only once."""
    if not user_id:
        return
    params = (user_id, kind[:30], title[:120], (message or None) and message[:300],
              (link or None) and link[:255], dedupe_key)
    verb = "INSERT IGNORE" if dedupe_key else "INSERT"
    execute(f"{verb} INTO notifications (user_id, kind, title, message, link, dedupe_key) "
            "VALUES (%s, %s, %s, %s, %s, %s)", params)


def notify_admins(kind, title, message=None, link=None):
    for row in query_all("SELECT id FROM users WHERE role = %s AND account_status = 'APPROVED'",
                         (ROLE_ADMIN,)):
        notify(row["id"], kind, title, message, link)


def _release(user_id, prefix, still_active):
    """Clear the dedupe key of alerts whose condition no longer applies."""
    rows = query_all("SELECT id, dedupe_key FROM notifications WHERE user_id = %s "
                     "AND dedupe_key LIKE %s", (user_id, prefix + "%"))
    gone = [r["id"] for r in rows if r["dedupe_key"] not in still_active]
    if gone:
        execute(f"UPDATE notifications SET dedupe_key = NULL WHERE id IN "
                f"({', '.join(['%s'] * len(gone))})", tuple(gone))


def _expiry_alerts(user_id, rows, link):
    """rows: [{id, batch_code, product_name, expiry_date}] with stock still on hand."""
    warn = int(current_app.config.get("EXPIRY_WARNING_DAYS", 30))
    today = date.today()
    active = set()
    for r in rows:
        expiry = r["expiry_date"]
        if expiry is None:
            continue
        if expiry < today:
            key, title = f"expired:{r['id']}", "Batch expired"
            text = f"{r['product_name']} batch {r['batch_code']} expired on {expiry:%d %b %Y}."
        elif expiry <= today + timedelta(days=warn):
            key, title = f"expiring:{r['id']}", "Batch expiring soon"
            text = f"{r['product_name']} batch {r['batch_code']} expires on {expiry:%d %b %Y}."
        else:
            continue
        active.add(key)
        notify(user_id, "EXPIRY", title, text, link, key)
    _release(user_id, "expired:", active)
    _release(user_id, "expiring:", active)


def sync_alerts(user):
    """Add low-stock and expiry alerts for a manufacturer or dealer."""
    if user.role == ROLE_MANUFACTURER:
        from modules import raw_materials
        active = set()
        for m in raw_materials.low_stock(user.id):
            key = f"low:{m['id']}"
            active.add(key)
            notify(user.id, "LOW_STOCK", "Low stock: " + m["material_name"],
                   f"{m['current_stock']:g} {m['unit']} left; the minimum is "
                   f"{m['minimum_stock']:g} {m['unit']}.",
                   f"/manufacturer/raw-materials/{m['id']}", key)
        _release(user.id, "low:", active)
        _expiry_alerts(user.id, query_all(
            "SELECT b.id, b.batch_code, b.expiry_date, p.product_name "
            "FROM production_batches b JOIN products p ON p.id = b.product_id "
            "WHERE b.manufacturer_id = %s AND b.expiry_date IS NOT NULL AND EXISTS "
            "(SELECT 1 FROM finished_goods_inventory g WHERE g.batch_id = b.id "
            "AND g.quantity_available > 0)", (user.id,)),
            "/manufacturer/inventory/finished-goods")
    elif user.role == ROLE_DISTRIBUTOR:
        active = set()
        for p in query_all(
                "SELECT s.product_id AS id, MAX(p.product_name) AS product_name, "
                "SUM(s.quantity_available) AS free FROM distributor_stock s "
                "JOIN products p ON p.id = s.product_id "
                "WHERE s.distributor_id = %s GROUP BY s.product_id "
                "HAVING SUM(s.quantity_received) > 0 AND SUM(s.quantity_available) <= %s",
                (user.id, LOW_STOCK_PACKS)):
            key = f"low:{p['id']}"
            active.add(key)
            notify(user.id, "LOW_STOCK", "Low stock: " + p["product_name"],
                   f"{int(p['free'])} pack(s) left in free stock.",
                   "/distributor/inventory", key)
        _release(user.id, "low:", active)
        _expiry_alerts(user.id, query_all(
            "SELECT b.id, b.batch_code, b.expiry_date, MAX(p.product_name) AS product_name "
            "FROM distributor_stock s JOIN production_batches b ON b.id = s.batch_id "
            "JOIN products p ON p.id = s.product_id "
            "WHERE s.distributor_id = %s AND s.quantity_available > 0 "
            "AND b.expiry_date IS NOT NULL GROUP BY b.id, b.batch_code, b.expiry_date",
            (user.id,)), "/distributor/inventory")


def maybe_sync(user):
    """Run sync_alerts at most every SYNC_EVERY seconds per session."""
    if user.role not in (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR):
        return
    now = time.time()
    if now - session.get("alerts_synced", 0) >= SYNC_EVERY:
        sync_alerts(user)
        session["alerts_synced"] = now


# --- Reading --------------------------------------------------------------------------------
def unread_count(user_id):
    return query_one("SELECT COUNT(*) AS n FROM notifications WHERE user_id = %s "
                     "AND is_read = 0", (user_id,))["n"]


def _decorate(rows):
    for r in rows:
        r["icon"] = ICONS.get(r["kind"], "bell")
    return rows


def listing(user_id, state="", page=1):
    where, params = "user_id = %s", [user_id]
    if state == "unread":
        where += " AND is_read = 0"
    elif state == "read":
        where += " AND is_read = 1"
    total = query_one(f"SELECT COUNT(*) AS n FROM notifications WHERE {where}",
                      tuple(params))["n"]
    pages = max(1, -(-total // PER_PAGE))
    page = min(max(page, 1), pages)
    rows = query_all(f"SELECT * FROM notifications WHERE {where} "
                     "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                     (*params, PER_PAGE, (page - 1) * PER_PAGE))
    return _decorate(rows), total, page, pages


def bell():
    """The unread count shown on the top-bar bell for the signed-in business user.

    Stock and expiry alerts are checked when the dashboard is opened (at most
    every SYNC_EVERY seconds) and whenever the notification centre is opened;
    other pages, such as reports, only read.
    """
    if not current_user.is_authenticated or current_user.role == ROLE_ADMIN:
        return {"count": 0}
    if (request.endpoint or "").startswith("dashboards."):
        try:
            maybe_sync(current_user)
        except Exception:  # an alert check must never break the dashboard
            current_app.logger.exception("Stock/expiry alert check failed")
    return {"count": unread_count(current_user.id)}


def _own(notification_id):
    row = query_one("SELECT * FROM notifications WHERE id = %s AND user_id = %s",
                    (notification_id, current_user.id))
    if row is None:
        abort(404)
    return row


def _mark(notification_id):
    execute("UPDATE notifications SET is_read = 1, read_at = NOW() WHERE id = %s "
            "AND user_id = %s AND is_read = 0", (notification_id, current_user.id))


def _safe_link(link):
    """Only same-site paths are followed (never another website)."""
    if link and link.startswith("/") and not link.startswith("//") and "\\" not in link:
        return link
    return None


# --- Routes ---------------------------------------------------------------------------------
BUSINESS = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER)


def _business_only():
    if current_user.role not in BUSINESS:
        abort(403)


def render_centre():
    _business_only()
    sync_alerts(current_user)
    state = request.args.get("state", "")
    if state not in FILTERS:
        state = ""
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    rows, total, page, pages = listing(current_user.id, state, page)
    return render_template("notifications/index.html", notes=rows, total=total, page=page,
                           pages=pages, state=state, filters=FILTERS,
                           unread=unread_count(current_user.id))


@notifications_bp.route("/notifications")
@login_required
def index():
    return render_centre()


@notifications_bp.route("/notifications/<int:notification_id>/open")
@login_required
def open_notification(notification_id):
    _business_only()
    row = _own(notification_id)
    _mark(row["id"])
    return redirect(_safe_link(row["link"]) or url_for("notifications.index"))


@notifications_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def mark_read(notification_id):
    _business_only()
    _mark(_own(notification_id)["id"])
    return redirect(request.referrer if _safe_link(_path(request.referrer))
                    else url_for("notifications.index"))


@notifications_bp.route("/notifications/read-all", methods=["POST"])
@login_required
def mark_all_read():
    _business_only()
    count, _ = execute("UPDATE notifications SET is_read = 1, read_at = NOW() "
                       "WHERE user_id = %s AND is_read = 0", (current_user.id,))
    flash(f"{count} notification{'s' if count != 1 else ''} marked as read." if count
          else "There were no unread notifications.", "success")
    return redirect(url_for("notifications.index"))


def _path(referrer):
    """The path of a same-site referrer, else None."""
    if not referrer:
        return None
    host = request.host_url.rstrip("/")
    return referrer[len(host):] if referrer.startswith(host + "/") else None

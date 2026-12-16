"""
CoatWise - Contact Support.

Manufacturers, dealers and customers raise support tickets (complaint,
query, technical issue...) with an optional attachment. Each ticket gets a
unique ID (TKT-00001) and a conversation: the user's description, the
administrator's replies, the user's follow-ups and every status change.

Statuses: Open -> In Progress -> Resolved -> Closed. The user is notified
when an administrator replies or changes the status; the administrators are
notified of new tickets. A user sees only their own tickets.
"""

import os
import uuid

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user, login_required

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import CatalogError
from modules.notifications import notify, notify_admins
from modules.role_management import (ROLE_ADMIN, ROLE_DEALER, ROLE_DISTRIBUTOR,
                                     ROLE_MANUFACTURER, role_required)

support_bp = Blueprint("support", __name__)

USERS = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER)
CATEGORIES = {"COMPLAINT": "Complaint", "QUERY": "Query", "TECHNICAL": "Technical issue",
              "ORDER": "Order or delivery", "PAYMENT": "Payment", "OTHER": "Other"}
STATUSES = {"OPEN": "Open", "IN_PROGRESS": "In Progress", "RESOLVED": "Resolved",
            "CLOSED": "Closed"}
SUBJECT_MAX, TEXT_MAX = 150, 2000
ATTACHMENT_MAX = 900 * 1024
ATTACHMENT_TYPES = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png", b"%PDF-": ".pdf"}
PER_PAGE = 25


def upload_dir():
    path = os.path.join(current_app.root_path, "uploads", "support")
    os.makedirs(path, exist_ok=True)
    return path


def _attachment(file):
    """Validate and store an optional attachment; returns (stored name, original name)."""
    if file is None or not file.filename:
        return None, None
    data = file.read(ATTACHMENT_MAX + 1)
    if len(data) > ATTACHMENT_MAX:
        raise CatalogError("The attachment is too large (900 KB at most).",
                           field={"attachment": "900 KB at most."})
    extension = next((ext for magic, ext in ATTACHMENT_TYPES.items()
                      if data.startswith(magic)), None)
    if extension is None:
        raise CatalogError("The attachment must be a JPEG or PNG image or a PDF file.",
                           field={"attachment": "JPEG, PNG or PDF only."})
    name = uuid.uuid4().hex + extension
    with open(os.path.join(upload_dir(), name), "wb") as fh:
        fh.write(data)
    original = os.path.basename(file.filename.replace("\\", "/"))[:150] or "attachment" + extension
    return name, original


# --- Rules ----------------------------------------------------------------------------------
def validate(form):
    data = {"category": (form.get("category") or "").strip(),
            "subject": (form.get("subject") or "").strip(),
            "description": (form.get("description") or "").strip()}
    errors = {}
    if data["category"] not in CATEGORIES:
        errors["category"] = "Choose an issue category."
    if not data["subject"]:
        errors["subject"] = "Enter a subject."
    elif len(data["subject"]) > SUBJECT_MAX:
        errors["subject"] = f"Keep the subject to {SUBJECT_MAX} characters."
    if len(data["description"]) < 10:
        errors["description"] = "Describe the issue (at least 10 characters)."
    elif len(data["description"]) > TEXT_MAX:
        errors["description"] = f"Keep the description to {TEXT_MAX} characters."
    return data, errors


def create_ticket(user, form, file=None):
    data, errors = validate(form)
    if errors:
        raise CatalogError(next(iter(errors.values())), field=errors)
    stored, original = _attachment(file)
    with transaction():
        _, ticket_id = execute(
            "INSERT INTO support_tickets (user_id, category, subject, description, "
            "attachment_path, attachment_name) VALUES (%s, %s, %s, %s, %s, %s)",
            (user.id, data["category"], data["subject"], data["description"], stored, original))
        number = f"TKT-{ticket_id:05d}"
        execute("UPDATE support_tickets SET ticket_number = %s WHERE id = %s",
                (number, ticket_id))
        execute("INSERT INTO support_messages (ticket_id, author_id, from_admin, message, "
                "new_status) VALUES (%s, %s, 0, %s, 'OPEN')",
                (ticket_id, user.id, data["description"]))
        notify_admins("SUPPORT", "New support ticket",
                      f"{number} ({CATEGORIES[data['category']]}): {data['subject']}",
                      f"/admin/support/{number}")
    return number


def _lock(number):
    ticket = query_one("SELECT * FROM support_tickets WHERE ticket_number = %s FOR UPDATE",
                       (number,))
    if ticket is None:
        raise CatalogError("Ticket not found.", http_status=404)
    return ticket


def user_reply(number, user, message):
    message = (message or "").strip()
    if not message:
        raise CatalogError("Write a message before sending.")
    with transaction():
        ticket = _lock(number)
        if ticket["user_id"] != user.id:
            raise CatalogError("Ticket not found.", http_status=404)
        if ticket["status"] == "CLOSED":
            raise CatalogError("This ticket is closed. Please open a new ticket.")
        # A reply to a resolved ticket reopens it.
        reopen = ticket["status"] == "RESOLVED"
        execute("INSERT INTO support_messages (ticket_id, author_id, from_admin, message, "
                "new_status) VALUES (%s, %s, 0, %s, %s)",
                (ticket["id"], user.id, message[:TEXT_MAX], "OPEN" if reopen else None))
        execute("UPDATE support_tickets SET status = %s, updated_at = NOW() WHERE id = %s",
                ("OPEN" if reopen else ticket["status"], ticket["id"]))
        notify_admins("SUPPORT", "Support ticket reply", f"{number}: {message[:150]}",
                      f"/admin/support/{number}")


def admin_update(number, admin, message, status):
    """An administrator replies and/or changes the status; the user is notified."""
    message = (message or "").strip()
    status = (status or "").strip()
    if status and status not in STATUSES:
        raise CatalogError("Choose a valid status.")
    with transaction():
        ticket = _lock(number)
        changed = status and status != ticket["status"]
        if not message and not changed:
            raise CatalogError("Write a reply or choose a new status.")
        execute("INSERT INTO support_messages (ticket_id, author_id, from_admin, message, "
                "new_status) VALUES (%s, %s, 1, %s, %s)",
                (ticket["id"], admin.id, message[:TEXT_MAX] or None,
                 status if changed else None))
        execute("UPDATE support_tickets SET status = %s, updated_at = NOW() WHERE id = %s",
                (status if changed else ticket["status"], ticket["id"]))
        link = f"/support/{number}"
        if message:
            notify(ticket["user_id"], "SUPPORT", "Support replied to your ticket",
                   f"{number}: {message[:150]}", link)
        if changed:
            notify(ticket["user_id"], "SUPPORT", f"Ticket {STATUSES[status].lower()}",
                   f"{number} ({ticket['subject'][:100]}) is now {STATUSES[status]}.", link)


# --- Reading --------------------------------------------------------------------------------
def tickets(user_id=None, status="", category="", q="", page=1):
    where, params = ["1 = 1"], []
    if user_id is not None:
        where.append("t.user_id = %s")
        params.append(user_id)
    if status in STATUSES:
        where.append("t.status = %s")
        params.append(status)
    if category in CATEGORIES:
        where.append("t.category = %s")
        params.append(category)
    if q:
        where.append("(t.ticket_number LIKE %s OR t.subject LIKE %s)")
        params += [f"%{q}%", f"%{q}%"]
    sql_where = " AND ".join(where)
    total = query_one(f"SELECT COUNT(*) AS n FROM support_tickets t WHERE {sql_where}",
                      tuple(params))["n"]
    pages = max(1, -(-total // PER_PAGE))
    page = min(max(page, 1), pages)
    rows = query_all(
        "SELECT t.*, u.full_name, u.company_name, u.role, "
        "(SELECT COUNT(*) FROM support_messages m WHERE m.ticket_id = t.id "
        "AND m.message IS NOT NULL) AS messages "
        f"FROM support_tickets t JOIN users u ON u.id = t.user_id WHERE {sql_where} "
        "ORDER BY FIELD(t.status, 'OPEN', 'IN_PROGRESS', 'RESOLVED', 'CLOSED'), "
        "t.updated_at DESC, t.id DESC LIMIT %s OFFSET %s",
        (*params, PER_PAGE, (page - 1) * PER_PAGE))
    return rows, total, page, pages


def status_counts(user_id=None):
    sql = "SELECT status, COUNT(*) AS n FROM support_tickets"
    rows = query_all(sql + (" WHERE user_id = %s" if user_id else "") + " GROUP BY status",
                     (user_id,) if user_id else ())
    counts = {key: 0 for key in STATUSES}
    counts.update({r["status"]: r["n"] for r in rows})
    return counts


def open_count():
    return query_one("SELECT COUNT(*) AS n FROM support_tickets WHERE status = 'OPEN'")["n"]


def get_ticket(number):
    return query_one(
        "SELECT t.*, u.full_name, u.company_name, u.email, u.role FROM support_tickets t "
        "JOIN users u ON u.id = t.user_id WHERE t.ticket_number = %s", (number,))


def conversation(ticket_id):
    return query_all(
        "SELECT m.*, u.full_name AS author_name FROM support_messages m "
        "LEFT JOIN users u ON u.id = m.author_id WHERE m.ticket_id = %s "
        "ORDER BY m.created_at, m.id", (ticket_id,))


# --- Routes ---------------------------------------------------------------------------------
def _page_number():
    try:
        return int(request.args.get("page", 1))
    except ValueError:
        return 1


def _ticket_or_404(number, admin=False):
    ticket = get_ticket(number)
    if ticket is None or (not admin and ticket["user_id"] != current_user.id):
        abort(404)
    return ticket


def _common():
    return {"categories": CATEGORIES, "statuses": STATUSES}


@support_bp.route("/support")
@login_required
@role_required(*USERS)
def index():
    status = request.args.get("status", "")
    rows, total, page, pages = tickets(current_user.id, status, page=_page_number())
    return render_template("support/index.html", tickets=rows, total=total, page=page,
                           pages=pages, status=status, counts=status_counts(current_user.id),
                           admin=False, **_common())


@support_bp.route("/support/new", methods=["GET", "POST"])
@login_required
@role_required(*USERS)
def new():
    form, errors = {"category": request.args.get("category", "")}, {}
    if request.method == "POST":
        form = request.form.to_dict()
        try:
            number = create_ticket(current_user, request.form, request.files.get("attachment"))
        except CatalogError as exc:
            errors = exc.field if isinstance(exc.field, dict) else {}
            flash(exc.message, "danger")
        else:
            flash(f"Ticket {number} has been submitted. You will be notified when support "
                  "replies.", "success")
            return redirect(url_for("support.detail", number=number))
    return render_template("support/new.html", form=form, errors=errors,
                           subject_max=SUBJECT_MAX, text_max=TEXT_MAX,
                           **_common()), (400 if errors else 200)


@support_bp.route("/support/<number>", methods=["GET", "POST"])
@login_required
@role_required(*USERS)
def detail(number):
    ticket = _ticket_or_404(number)
    if request.method == "POST":
        try:
            user_reply(number, current_user, request.form.get("message"))
        except CatalogError as exc:
            flash(exc.message, "danger")
        else:
            flash("Your message has been sent.", "success")
        return redirect(url_for("support.detail", number=number))
    return render_template("support/detail.html", ticket=ticket,
                           messages=conversation(ticket["id"]), admin=False, **_common())


@support_bp.route("/support/<number>/attachment")
@login_required
@role_required(*USERS, ROLE_ADMIN)
def attachment(number):
    ticket = _ticket_or_404(number, admin=current_user.role == ROLE_ADMIN)
    if not ticket["attachment_path"]:
        abort(404)
    path = os.path.join(upload_dir(), os.path.basename(ticket["attachment_path"]))
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, download_name=ticket["attachment_name"] or os.path.basename(path),
                     as_attachment=ticket["attachment_path"].endswith(".pdf"), max_age=0)


# --- Administrator --------------------------------------------------------------------------
@support_bp.route("/admin/support")
@login_required
@role_required(ROLE_ADMIN)
def admin_index():
    status = request.args.get("status", "")
    category = request.args.get("category", "")
    q = (request.args.get("q") or "").strip()[:40]
    rows, total, page, pages = tickets(None, status, category, q, _page_number())
    return render_template("support/index.html", tickets=rows, total=total, page=page,
                           pages=pages, status=status, category=category, q=q,
                           counts=status_counts(), admin=True, **_common())


@support_bp.route("/admin/support/<number>", methods=["GET", "POST"])
@login_required
@role_required(ROLE_ADMIN)
def admin_detail(number):
    ticket = _ticket_or_404(number, admin=True)
    if request.method == "POST":
        try:
            admin_update(number, current_user, request.form.get("message"),
                         request.form.get("status"))
        except CatalogError as exc:
            flash(exc.message, "danger")
        else:
            flash(f"Ticket {number} has been updated and the user notified.", "success")
        return redirect(url_for("support.admin_detail", number=number))
    return render_template("support/detail.html", ticket=ticket,
                           messages=conversation(ticket["id"]), admin=True, **_common())

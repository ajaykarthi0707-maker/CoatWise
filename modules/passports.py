"""Phase 5 - Digital Product Passports.

A passport is issued by the manufacturer for one production batch whose
quality test PASSED - never for a failed, untested or still-testing batch - and
each batch has at most one (unique keys on the batch and on the test). The
product, batch and manufacturer details are copied into the passport when it
is issued, so it keeps showing what was approved even if the product record
changes later.

Every passport has a QR code. It holds the public verification link
``/verify/<token>``; the 32-character random token is the secret part, so
passports cannot be found by guessing. Anyone who scans it - no sign-in
needed - sees whether the passport is genuine and valid (ACTIVE), expired or
revoked, with its product, batch, manufacturing and quality information.
Costs, suppliers and the formulation's ingredients are never shown.

Signed-in distributors and dealers (and Admin) can also look a passport up by
its passport ID or scan its QR code in the app. Only the manufacturer that
issued a passport can revoke it.
"""
import io
import re
import secrets
from datetime import date, datetime

import pymysql
import segno
from flask import (Blueprint, Response, abort, current_app, flash, redirect, render_template,
                   request, url_for)
from flask_login import current_user, login_required

from database.db import execute, query_all, query_one, transaction
from modules import products, quality
from modules.catalog_common import CatalogError, is_duplicate_key, like_pattern, owner_id, search_text
from modules.role_management import (ROLE_ADMIN, ROLE_DEALER, ROLE_DISTRIBUTOR, ROLE_MANUFACTURER,
                                     role_required)

passports_bp = Blueprint("passports", __name__)

ACTIVE, REVOKED = "ACTIVE", "REVOKED"
VALID, EXPIRED = "VALID", "EXPIRED"
VALIDITY_LABELS = {VALID: "Valid", EXPIRED: "Expired", REVOKED: "Revoked"}
REASON_MAX = 255
_CODE = re.compile(r"^DPP-\d{3,}-\d{5,}$")
_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_VERIFY_LINK = re.compile(r"/verify/([0-9a-f]{32})(?:[/?#]|$)")


def passport_code(manufacturer_id, number):
    """Unique passport ID, e.g. DPP-007-00002 (manufacturer 7, its 2nd passport)."""
    return f"DPP-{manufacturer_id:03d}-{number:05d}"


def verify_url(token):
    """The public link printed in the QR code."""
    base = current_app.config.get("APP_BASE_URL")
    if base:
        return base + url_for("passports.verify", token=token)
    return url_for("passports.verify", token=token, _external=True)


def qr_svg(token, scale=6):
    """The passport's QR code as an SVG document (bytes)."""
    buffer = io.BytesIO()
    segno.make(verify_url(token), error="m").save(
        buffer, kind="svg", scale=scale, border=2, xmldecl=False,
        title="CoatWise passport verification code",
    )
    return buffer.getvalue()


def validity(passport, today=None):
    """VALID, EXPIRED or REVOKED."""
    if passport["status"] == REVOKED:
        return REVOKED
    expiry = passport["expiry_date"]
    if expiry is not None and expiry < (today or date.today()):
        return EXPIRED
    return VALID


def _parse_expiry(value, manufactured_on):
    text = str(value or "").strip()
    if not text:
        return None, None
    try:
        expiry = date.fromisoformat(text)
    except ValueError:
        return None, "Enter the expiry date as YYYY-MM-DD."
    if expiry <= manufactured_on:
        return None, "The expiry date must be after the manufacturing date."
    if expiry < date.today():
        return None, "The expiry date is already in the past."
    return expiry, None


# =========================================================================================
# Issue and revoke
# =========================================================================================
def issue_passport(manufacturer_id, user_id, batch_id, expiry_date=None):
    """Issue the passport of a batch whose quality test PASSED. Returns its code."""
    with transaction():
        batch = query_one(
            "SELECT b.*, f.version_number FROM production_batches b "
            "JOIN formulations f ON f.id = b.formulation_id "
            "WHERE b.id = %s AND b.manufacturer_id = %s FOR UPDATE",
            (batch_id, manufacturer_id),
        )
        if batch is None:
            raise CatalogError("Production batch not found.", http_status=404)
        test = query_one("SELECT * FROM quality_tests WHERE batch_id = %s FOR UPDATE", (batch_id,))
        if batch["status"] != "COMPLETED" or test is None:
            raise CatalogError("This batch has not been quality tested. Only a batch that "
                               "passed quality testing can receive a product passport.")
        if test["status"] == quality.FAILED:
            raise CatalogError("This batch FAILED quality testing. A failed batch cannot "
                               "receive a product passport.")
        if test["status"] != quality.PASSED:
            raise CatalogError("Quality testing of this batch is not finished. Submit a passing "
                               "result before issuing a passport.")
        if not query_one("SELECT id FROM finished_goods_inventory WHERE batch_id = %s "
                         "AND quantity_produced > 0 LIMIT 1", (batch_id,)):
            raise CatalogError("This batch passed quality testing but has not been packed yet. "
                               "Pack it under Packaging before issuing its passport.")
        existing = query_one("SELECT passport_code FROM digital_product_passports "
                             "WHERE batch_id = %s", (batch_id,))
        if existing:
            raise CatalogError(f"This batch already has passport {existing['passport_code']}. "
                               "Each batch has one passport.")
        manufactured_on = batch["completed_at"].date()
        expiry, problem = _parse_expiry(expiry_date, manufactured_on)
        if problem:
            raise CatalogError(problem, field="expiry_date", http_status=400)

        product = query_one("SELECT * FROM products WHERE id = %s", (batch["product_id"],))
        if expiry is None:
            # No date entered: the passport shows its batch's expiry date (manufacturing
            # date + the product's shelf life), worked out again if the batch has none.
            expiry = batch["expiry_date"]
            if expiry is None or expiry <= manufactured_on:
                expiry = products.expiry_for(product, manufactured_on)
        company = query_one("SELECT company_name, company_address FROM users WHERE id = %s "
                            "FOR UPDATE", (manufacturer_id,))
        number = query_one(
            "SELECT COALESCE(MAX(passport_number), 0) + 1 AS n FROM digital_product_passports "
            "WHERE manufacturer_id = %s", (manufacturer_id,),
        )["n"]
        code = passport_code(manufacturer_id, number)
        try:
            execute(
                "INSERT INTO digital_product_passports (manufacturer_id, passport_number, "
                "passport_code, verify_token, batch_id, quality_test_id, product_id, status, "
                "manufacturer_name, manufacturer_address, product_name, product_code, category, "
                "paint_type, description, packaging_sizes, batch_code, formulation_version, "
                "quantity_produced, quantity_unit, production_started_at, manufactured_at, "
                "manufacturing_date, expiry_date, approved_at, issued_by) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s, %s)",
                (manufacturer_id, number, code, secrets.token_hex(16), batch_id, test["id"],
                 product["id"], ACTIVE, company["company_name"], company["company_address"],
                 product["product_name"], product["product_code"], product["category"],
                 product["paint_type"], product["description"], product["packaging_sizes"],
                 batch["batch_code"], batch["version_number"], batch["actual_quantity"],
                 batch["unit"], batch["started_at"], batch["completed_at"], manufactured_on,
                 expiry, test["submitted_at"], user_id),
            )
        except pymysql.err.IntegrityError as exc:
            if is_duplicate_key(exc):
                raise CatalogError("This batch already has a product passport.") from exc
            raise
    return code


def revoke_passport(manufacturer_id, user_id, code, reason):
    """Withdraw a passport (for example after a recall). It then verifies as REVOKED."""
    reason = (reason or "").strip()
    if not reason:
        raise CatalogError("Give a reason for revoking the passport.", field="reason",
                           http_status=400)
    if len(reason) > REASON_MAX:
        raise CatalogError(f"The reason must be at most {REASON_MAX} characters.",
                           field="reason", http_status=400)
    with transaction():
        row = query_one("SELECT id, status FROM digital_product_passports WHERE passport_code = %s "
                        "AND manufacturer_id = %s FOR UPDATE", (code, manufacturer_id))
        if row is None:
            raise CatalogError("Passport not found.", http_status=404)
        if row["status"] == REVOKED:
            raise CatalogError("This passport has already been revoked.")
        execute("UPDATE digital_product_passports SET status = %s, revoked_at = NOW(), "
                "revoked_by = %s, revoke_reason = %s WHERE id = %s",
                (REVOKED, user_id, reason, row["id"]))


# =========================================================================================
# Reading
# =========================================================================================
PASSPORT_COLUMNS = (
    "d.*, t.test_code, t.test_date, t.tested_by_name, t.remarks AS test_remarks, "
    "t.status AS quality_status, ui.full_name AS issued_by_name, "
    "(SELECT GROUP_CONCAT(CONCAT(g.pack_size, ' x ', g.quantity_produced) "
    "  ORDER BY g.pack_unit, g.pack_quantity SEPARATOR ', ') FROM finished_goods_inventory g "
    "  WHERE g.batch_id = d.batch_id AND g.quantity_produced > 0) AS packed_sizes"
)
PASSPORT_FROM = (
    "FROM digital_product_passports d JOIN quality_tests t ON t.id = d.quality_test_id "
    "LEFT JOIN users ui ON ui.id = d.issued_by"
)


def _decorate(row):
    if row is not None:
        row["validity"] = validity(row)
        row["validity_label"] = VALIDITY_LABELS[row["validity"]]
    return row


def get_by_code(code, manufacturer_id=None):
    sql = f"SELECT {PASSPORT_COLUMNS} {PASSPORT_FROM} WHERE d.passport_code = %s"
    params = [code]
    if manufacturer_id is not None:
        sql += " AND d.manufacturer_id = %s"
        params.append(manufacturer_id)
    return _decorate(query_one(sql, params))


def get_by_token(token):
    if not _TOKEN.match(token or ""):
        return None
    return _decorate(query_one(f"SELECT {PASSPORT_COLUMNS} {PASSPORT_FROM} "
                               "WHERE d.verify_token = %s", (token,)))


def list_passports(manufacturer_id=None, q="", status="", active_only=False):
    sql = f"SELECT {PASSPORT_COLUMNS} {PASSPORT_FROM} WHERE 1 = 1"
    params = []
    if manufacturer_id is not None:
        sql += " AND d.manufacturer_id = %s"
        params.append(manufacturer_id)
    if q:
        sql += (" AND (d.passport_code LIKE %s OR d.batch_code LIKE %s OR d.product_name LIKE %s "
                "OR d.product_code LIKE %s OR d.manufacturer_name LIKE %s)")
        params.extend([like_pattern(q)] * 5)
    if active_only or status == ACTIVE:
        sql += " AND d.status = 'ACTIVE'"
    elif status == REVOKED:
        sql += " AND d.status = 'REVOKED'"
    sql += " ORDER BY d.issued_at DESC, d.id DESC"
    return [_decorate(r) for r in query_all(sql, params)]


def ready_for_passport(manufacturer_id):
    """Batches whose test PASSED, that are packed and that have no passport yet."""
    return query_all(
        "SELECT t.id AS test_id, t.test_code, t.submitted_at, b.id AS batch_id, b.batch_code, "
        "b.completed_at, b.expiry_date, b.actual_quantity, b.unit, p.product_name, p.product_code "
        "FROM quality_tests t JOIN production_batches b ON b.id = t.batch_id "
        "JOIN products p ON p.id = t.product_id "
        "LEFT JOIN digital_product_passports d ON d.quality_test_id = t.id "
        "WHERE t.manufacturer_id = %s AND t.status = 'PASSED' AND d.id IS NULL "
        "AND EXISTS (SELECT 1 FROM finished_goods_inventory g WHERE g.batch_id = b.id "
        "AND g.quantity_produced > 0) "
        "ORDER BY t.submitted_at DESC", (manufacturer_id,),
    )


def passport_results(passport):
    """The approved quality results shown on a passport."""
    return quality.results(passport["quality_test_id"])


def find(text):
    """A passport from a passport ID or a scanned/pasted verification link."""
    text = (text or "").strip()
    match = _VERIFY_LINK.search(text)
    if match:
        return get_by_token(match.group(1))
    if _TOKEN.match(text):
        return get_by_token(text)
    code = text.upper()
    return get_by_code(code) if _CODE.match(code) else None


def record_verification(passport_id):
    execute("UPDATE digital_product_passports SET verification_count = verification_count + 1, "
            "last_verified_at = NOW() WHERE id = %s", (passport_id,))


def manufacturer_stats(manufacturer_id):
    row = query_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'ACTIVE'), 0) AS active, "
        "COALESCE(SUM(status = 'REVOKED'), 0) AS revoked, "
        "COALESCE(SUM(verification_count), 0) AS verifications "
        "FROM digital_product_passports WHERE manufacturer_id = %s", (manufacturer_id,),
    )
    return {k: int(v) for k, v in row.items()}


# =========================================================================================
# Manufacturer pages
# =========================================================================================
@passports_bp.route("/manufacturer/passports")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    status = status if status in (ACTIVE, REVOKED) else ""
    return render_template(
        "passports/index.html", passports=list_passports(mine, q, status),
        ready=ready_for_passport(mine), counts=manufacturer_stats(mine), q=q, status=status,
        today=date.today().isoformat(),
    )


@passports_bp.route("/manufacturer/passports/issue", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def issue():
    batch_id = quality._as_int(request.form.get("batch_id"))
    if batch_id is None:
        abort(404)
    try:
        code = issue_passport(owner_id(), current_user.id, batch_id,
                              request.form.get("expiry_date"))
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
        return redirect(request.referrer if _same_site(request.referrer)
                        else url_for("passports.index"))
    flash(f"Digital Product Passport {code} has been issued with its QR code.", "success")
    return redirect(url_for("passports.manage", code=code))


@passports_bp.route("/manufacturer/passports/<code>")
@role_required(ROLE_MANUFACTURER)
def manage(code):
    passport = get_by_code(code, owner_id())
    if passport is None:
        abort(404)
    return render_template("passports/detail.html", passport=passport,
                           rows=passport_results(passport), owner=True,
                           link=verify_url(passport["verify_token"]))


@passports_bp.route("/manufacturer/passports/<code>/qr.svg")
@role_required(ROLE_MANUFACTURER, ROLE_ADMIN)
def qr(code):
    scope = owner_id() if current_user.role == ROLE_MANUFACTURER else None
    passport = get_by_code(code, scope)
    if passport is None:
        abort(404)
    response = Response(qr_svg(passport["verify_token"]), mimetype="image/svg+xml")
    if request.args.get("download"):
        response.headers["Content-Disposition"] = f'attachment; filename="{code}-qr.svg"'
    return response


@passports_bp.route("/manufacturer/passports/<code>/revoke", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def revoke(code):
    try:
        revoke_passport(owner_id(), current_user.id, code, request.form.get("reason"))
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
    else:
        flash(f"Passport {code} has been revoked. Scanning it now shows that it is no "
              "longer valid.", "warning")
    return redirect(url_for("passports.manage", code=code))


# =========================================================================================
# Distributors, dealers and Admin: look up, scan and view
# =========================================================================================
def _lookup_page():
    q = search_text(request.args)
    lookup = (request.args.get("code") or "").strip()[:300]
    not_found = False
    if lookup:
        passport = find(lookup)
        if passport is not None:
            return redirect(url_for("passports.view", code=passport["passport_code"]))
        not_found = True
    return render_template("passports/lookup.html", passports=list_passports(q=q, active_only=True),
                           q=q, lookup=lookup, not_found=not_found), (404 if not_found else 200)


@passports_bp.route("/distributor/paint-passport")
@role_required(ROLE_DISTRIBUTOR)
def distributor_lookup():
    return _lookup_page()


@passports_bp.route("/dealer/paint-passport")
@role_required(ROLE_DEALER)
def dealer_lookup():
    return _lookup_page()


@passports_bp.route("/passports/<code>")
@login_required
def view(code):
    """Read-only passport for any signed-in user (the issuer manages it on its own page)."""
    passport = get_by_code(code.upper())
    if passport is None:
        abort(404)
    if current_user.role == ROLE_MANUFACTURER and passport["manufacturer_id"] == current_user.id:
        return redirect(url_for("passports.manage", code=passport["passport_code"]))
    return render_template("passports/detail.html", passport=passport,
                           rows=passport_results(passport), owner=False,
                           link=verify_url(passport["verify_token"])
                           if current_user.role == ROLE_ADMIN else None)


# =========================================================================================
# Public verification (QR code target, no sign-in)
# =========================================================================================
@passports_bp.route("/verify/<token>")
def verify(token):
    passport = get_by_token(token)
    if passport is None:
        return render_template("passports/public.html", passport=None), 404
    record_verification(passport["id"])
    return render_template("passports/public.html", passport=passport,
                           rows=passport_results(passport),
                           now_text=datetime.now().strftime("%d %b %Y, %H:%M"))


def _same_site(url):
    return bool(url) and url.startswith(request.host_url)

"""Phase 5 - Admin's read-only monitoring of quality control and product
passports across all manufacturers. Admin can look, but nothing here changes
data: tests and passports are recorded only by their manufacturer."""
from flask import Blueprint, abort, render_template, request

from database.db import query_all, query_one
from modules import passports, quality
from modules.catalog_common import search_text
from modules.role_management import ROLE_ADMIN, ROLE_MANUFACTURER, role_required

quality_overview_bp = Blueprint("quality_overview", __name__, url_prefix="/admin/quality")


def manufacturer_rows():
    """Quality figures per manufacturer."""
    return query_all(
        "SELECT u.id, u.company_name, u.full_name, "
        "(SELECT COUNT(*) FROM production_batches b WHERE b.manufacturer_id = u.id "
        "   AND b.status = 'COMPLETED') AS completed, "
        "(SELECT COUNT(*) FROM quality_tests t WHERE t.manufacturer_id = u.id "
        "   AND t.status = 'PASSED') AS passed, "
        "(SELECT COUNT(*) FROM quality_tests t WHERE t.manufacturer_id = u.id "
        "   AND t.status = 'FAILED') AS failed, "
        "(SELECT COUNT(*) FROM quality_tests t WHERE t.manufacturer_id = u.id "
        "   AND t.status = 'IN_PROGRESS') AS in_progress, "
        "(SELECT COUNT(*) FROM digital_product_passports d WHERE d.manufacturer_id = u.id) "
        "   AS passports "
        "FROM users u WHERE u.role = %s ORDER BY u.company_name, u.id", (ROLE_MANUFACTURER,),
    )


def recent_activity(limit=15):
    """Latest testing and passport events across all manufacturers."""
    return query_all(
        "SELECT * FROM ("
        "  SELECT t.created_at AS happened_at, 'TEST_STARTED' AS kind, t.id AS test_id, "
        "         t.test_code AS reference, b.batch_code, p.product_name, u.company_name "
        "  FROM quality_tests t JOIN production_batches b ON b.id = t.batch_id "
        "  JOIN products p ON p.id = t.product_id JOIN users u ON u.id = t.manufacturer_id "
        "  UNION ALL "
        "  SELECT t.submitted_at, CONCAT('TEST_', t.status), t.id, t.test_code, b.batch_code, "
        "         p.product_name, u.company_name "
        "  FROM quality_tests t JOIN production_batches b ON b.id = t.batch_id "
        "  JOIN products p ON p.id = t.product_id JOIN users u ON u.id = t.manufacturer_id "
        "  WHERE t.submitted_at IS NOT NULL "
        "  UNION ALL "
        "  SELECT d.issued_at, 'PASSPORT_ISSUED', d.quality_test_id, d.passport_code, d.batch_code, "
        "         d.product_name, d.manufacturer_name FROM digital_product_passports d "
        "  UNION ALL "
        "  SELECT d.revoked_at, 'PASSPORT_REVOKED', d.quality_test_id, d.passport_code, "
        "         d.batch_code, d.product_name, d.manufacturer_name "
        "  FROM digital_product_passports d WHERE d.revoked_at IS NOT NULL"
        ") events ORDER BY happened_at DESC LIMIT %s", (limit,),
    )


ACTIVITY_LABELS = {
    "TEST_STARTED": ("Quality test started", "play-circle", ""),
    "TEST_PASSED": ("Quality test passed", "patch-check", "approved"),
    "TEST_FAILED": ("Quality test failed", "x-octagon", "rejected"),
    "PASSPORT_ISSUED": ("Passport issued", "qr-code", "approved"),
    "PASSPORT_REVOKED": ("Passport revoked", "slash-circle", "rejected"),
}


@quality_overview_bp.route("")
@role_required(ROLE_ADMIN)
def index():
    data = quality.stats()
    q = search_text(request.args)
    activity = recent_activity()
    for row in activity:
        row["label"], row["icon"], row["tone"] = ACTIVITY_LABELS[row["kind"]]
    return render_template(
        "quality/admin_overview.html", tiles=quality.stat_tiles(data, link=False), counts=data,
        manufacturers=manufacturer_rows(), activity=activity,
        passports=passports.list_passports(q=q)[:50], q=q,
    )


@quality_overview_bp.route("/tests/<int:test_id>")
@role_required(ROLE_ADMIN)
def test(test_id):
    owner = query_one("SELECT manufacturer_id FROM quality_tests WHERE id = %s", (test_id,))
    if owner is None:
        abort(404)
    row = quality.get_test(owner["manufacturer_id"], test_id)
    rows = quality.results(test_id)
    company = query_one("SELECT company_name FROM users WHERE id = %s",
                        (owner["manufacturer_id"],))
    return render_template("quality/test.html", test=row, rows=rows,
                           counts=quality.summary(rows), form={}, errors={},
                           read_only=True, company=company)

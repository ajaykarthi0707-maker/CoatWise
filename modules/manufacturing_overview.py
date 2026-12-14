"""Phase 3 - Admin's read-only view of each manufacturer's products, raw
materials and formulations. Admin can look, but nothing here changes data."""
from flask import Blueprint, render_template

from database.db import query_all
from modules import formulations, products, raw_materials
from modules.catalog_common import STATUS_ACTIVE, manufacturer_name
from modules.raw_materials import LOW_STOCK_SQL
from modules.role_management import ROLE_ADMIN, ROLE_MANUFACTURER, role_required

manufacturing_overview_bp = Blueprint(
    "manufacturing_overview", __name__, url_prefix="/admin/manufacturing"
)


@manufacturing_overview_bp.route("")
@role_required(ROLE_ADMIN)
def index():
    rows = query_all(
        "SELECT u.id, u.company_name, u.full_name, u.account_status, "
        "(SELECT COUNT(*) FROM products p WHERE p.manufacturer_id = u.id) AS products, "
        "(SELECT COUNT(*) FROM products p WHERE p.manufacturer_id = u.id "
        "   AND p.status = %s) AS active_products, "
        "(SELECT COUNT(*) FROM formulations f WHERE f.manufacturer_id = u.id) AS formulations, "
        "(SELECT COUNT(*) FROM raw_materials m WHERE m.manufacturer_id = u.id) AS raw_materials, "
        f"(SELECT COUNT(*) FROM raw_materials m WHERE m.manufacturer_id = u.id AND {LOW_STOCK_SQL}) "
        "AS low_stock "
        "FROM users u WHERE u.role = %s ORDER BY u.company_name, u.id",
        (STATUS_ACTIVE, ROLE_MANUFACTURER),
    )
    return render_template("admin/manufacturing_overview.html", manufacturers=rows)


@manufacturing_overview_bp.route("/<int:manufacturer_id>")
@role_required(ROLE_ADMIN)
def manufacturer(manufacturer_id):
    company = manufacturer_name(manufacturer_id)
    return render_template(
        "admin/manufacturing_detail.html",
        company=company,
        products=products.list_products(manufacturer_id),
        materials=raw_materials.list_materials(manufacturer_id),
        formulations=formulations.list_formulations(manufacturer_id),
    )

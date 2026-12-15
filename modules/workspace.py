"""Business workspaces: what each dashboard shows, the sidebar navigation, and
the placeholder pages for modules that arrive in later phases.

Phase 3 adds the manufacturer's Product, Formulation and Raw Material modules
and Phase 4 its Production, Inventory and Cost modules; their dashboard
figures and charts are read from MySQL. Phase 5 adds Quality Control and
Digital Product Passports (looked up and scanned by distributors and dealers).
Phase 6 adds orders, dispatch and the distributor's stock; their counters are
read from MySQL too. Everything else is navigation.
"""
from collections import namedtuple

from flask import Blueprint, abort, render_template, request, url_for
from flask_login import current_user

from modules.role_management import (
    BUSINESS_ROLES,
    DASHBOARD_ENDPOINTS,
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
    role_required,
)

workspace_bp = Blueprint("workspace", __name__)

# A navigation section. ``endpoint`` is set only when the section already
# exists (for example the profile pages); otherwise it is a placeholder page.
# ``sidebar`` is False for sections already listed under "Account".
Section = namedtuple(
    "Section", "slug title icon summary endpoint sidebar", defaults=(None, True)
)

# The modules that own these numbers are built in later phases, so these
# counters stay at zero. Nothing here is an estimate.
NOT_YET_AVAILABLE = 0

WORKSPACES = {
    ROLE_MANUFACTURER: {
        "prefix": "manufacturer",
        "icon": "buildings",
        # Live figures come first (see manufacturer_stats); these follow.
        "stats": (
            ("Distributors connected", "diagram-3"),
        ),
        "connection": None,
        "sections": (
            Section("products", "Product Management", "palette",
                    "Create and maintain your paint product catalogue.",
                    "products.index"),
            Section("formulations", "Formulation Management", "eyedropper",
                    "Define the ingredients and quantities of each paint.",
                    "formulations.index"),
            Section("raw-materials", "Raw Material Management", "droplet-half",
                    "Track pigments, binders, solvents and other raw materials.",
                    "raw_materials.index"),
            Section("production", "Production Management", "gear-wide-connected",
                    "Plan, run and complete production batches.",
                    "production.index"),
            Section("inventory", "Inventory Management", "box-seam",
                    "Raw material and finished goods stock, with movement history.",
                    "inventory.index"),
            Section("costs", "Cost Management", "currency-rupee",
                    "Production expenses, batch costs and cost reports.",
                    "costs.index"),
            Section("quality-control", "Quality Control", "clipboard2-check",
                    "Test completed batches against your quality parameters.",
                    "quality.index"),
            Section("passports", "Digital Product Passports", "qr-code",
                    "Issue QR-coded passports for batches that passed quality testing.",
                    "passports.index"),
            Section("distributors", "Distributor Management", "diagram-3",
                    "Connect with distributors and manage those relationships."),
            Section("orders", "Order Management", "receipt",
                    "Accept orders from distributors, reserve stock and track them.",
                    "orders.manufacturer_orders"),
            Section("dispatches", "Dispatch Management", "truck",
                    "Transporter, tracking and delivery status of each shipment.",
                    "orders.manufacturer_dispatches"),
        ),
    },
    ROLE_DISTRIBUTOR: {
        "prefix": "distributor",
        "icon": "truck",
        "stats": (
            ("Dealers", "shop"),
        ),
        "connection": ("Connected manufacturer", "buildings"),
        "sections": (
            Section("manufacturers", "Manufacturer Connections", "buildings",
                    "Connect with the manufacturers that supply you."),
            Section("dealers", "Dealer Management", "shop",
                    "Manage the dealers you supply."),
            Section("inventory", "Inventory", "box-seam",
                    "Free and committed stock, prices for dealers and stock movements.",
                    "orders.distributor_inventory"),
            Section("orders", "Orders", "receipt",
                    "Place orders with manufacturers and receive orders from dealers.",
                    "orders.distributor_orders"),
            Section("deliveries", "Deliveries", "truck",
                    "Dispatch dealer orders and follow shipments coming to you.",
                    "orders.distributor_deliveries"),
            Section("payments", "Payments", "credit-card",
                    "Record and follow up payments."),
            Section("paint-passport", "Digital Paint Passport", "qr-code",
                    "Scan or look up a batch's passport to verify it is genuine and approved.",
                    "passports.distributor_lookup"),
        ),
    },
    ROLE_DEALER: {
        "prefix": "dealer",
        "icon": "shop",
        "stats": (),
        "connection": ("Connected distributor", "truck"),
        "sections": (
            Section("products", "Browse Paint Products", "palette",
                    "Browse the paint products distributors have in stock.",
                    "orders.dealer_products"),
            Section("place-order", "Place Orders", "cart-plus",
                    "Order paint from a distributor.", "orders.dealer_new_order"),
            Section("order-history", "Order History", "clock-history",
                    "Your orders, their status and delivery tracking.",
                    "orders.dealer_orders"),
            Section("inventory", "Inventory", "box-seam",
                    "Track the stock in your shop."),
            Section("paint-passport", "Digital Paint Passport", "qr-code",
                    "Scan or look up a batch's passport to verify it is genuine and approved.",
                    "passports.dealer_lookup"),
            Section("profile", "Profile Management", "person-gear",
                    "View and update your profile.", "profile.view", False),
        ),
    },
}


def section_url(role, section):
    if section.endpoint:
        return url_for(section.endpoint)
    return url_for(f"workspace.{WORKSPACES[role]['prefix']}_section", slug=section.slug)


def manufacturer_stats(manufacturer_id):
    """Phase 3 and 4 summary cards, counted from the manufacturer's own records."""
    from modules import costs, formulations, inventory, production, products, raw_materials
    from modules.catalog_common import fmt_money

    product_stats = products.stats(manufacturer_id)
    material_stats = raw_materials.stats(manufacturer_id)
    formulation_stats = formulations.stats(manufacturer_id)
    batch_stats = production.stats(manufacturer_id)
    stock = inventory.stats(manufacturer_id)
    cost_stats = costs.stats(manufacturer_id)
    phase4 = [
        {"label": "Total Production Batches", "icon": "boxes", "value": batch_stats["total"],
         "href": url_for("production.index"),
         "note": f"{batch_stats['planned']} draft or planned"},
        {"label": "Completed Batches", "icon": "check2-square",
         "value": batch_stats["completed"], "tone": "approved",
         "href": url_for("production.index", status="COMPLETED"), "note": "Finished production"},
        {"label": "Ongoing Batches", "icon": "gear-wide-connected",
         "value": batch_stats["ongoing"],
         "href": url_for("production.index", status="IN_PROGRESS"), "note": "In progress now"},
        {"label": "Total Raw Material Stock", "icon": "droplet-half",
         "value": inventory.stock_text(stock["raw_material_stock"]),
         "href": url_for("inventory.raw_materials_stock"),
         "note": "Active materials; kg and L shown separately"},
        {"label": "Finished Goods Stock", "icon": "box-seam",
         "value": stock["finished_goods_packs"],
         "href": url_for("inventory.finished_goods"),
         "note": f"packs available ({inventory.stock_text(stock['finished_goods_stock'])})"},
        {"label": "Total Production Cost", "icon": "currency-rupee",
         "value": fmt_money(cost_stats["total_production_cost"]),
         "href": url_for("costs.reports"),
         "note": f"{cost_stats['costed_batches']} completed batch"
                 f"{'es' if cost_stats['costed_batches'] != 1 else ''}"},
    ]
    phase3 = [
        {"label": "Total Products", "icon": "palette", "value": product_stats["total"],
         "href": url_for("products.index"),
         "note": f"{product_stats['inactive']} inactive"},
        {"label": "Active Products", "icon": "check2-circle", "value": product_stats["active"],
         "href": url_for("products.index", status="ACTIVE"), "tone": "approved",
         "note": "Available for sale"},
        {"label": "Total Formulations", "icon": "eyedropper", "value": formulation_stats["total"],
         "href": url_for("formulations.index"),
         "note": f"{formulation_stats['active']} active version"
                 f"{'s' if formulation_stats['active'] != 1 else ''}"},
        {"label": "Total Raw Materials", "icon": "droplet-half", "value": material_stats["total"],
         "href": url_for("raw_materials.index"),
         "note": f"{material_stats['active']} active"},
        {"label": "Low Stock Materials", "icon": "exclamation-triangle",
         "value": material_stats["low_stock"],
         "href": url_for("raw_materials.index", stock="low"),
         "tone": "pending" if material_stats["low_stock"] else "",
         "note": "At or below minimum level"},
    ]
    return phase3 + phase4


def order_stats(role, user_id):
    """Phase 6 order counters for a business dashboard, counted from MySQL."""
    from modules import distributor_stock, orders

    tiles = []
    if role in (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR):
        received = orders.stats_as_supplier(user_id)
    if role in (ROLE_DISTRIBUTOR, ROLE_DEALER):
        placed = orders.stats_as_buyer(user_id)
    if role == ROLE_MANUFACTURER:
        url = url_for("orders.manufacturer_orders")
        tiles += [
            {"label": "Distributor Orders", "icon": "receipt", "value": received["total"],
             "href": url, "note": f"{received['active']} in progress, "
                                  f"{received['delivered']} delivered"},
            {"label": "Orders Awaiting Decision", "icon": "hourglass-split",
             "value": received["pending"], "href": url_for("orders.manufacturer_orders",
                                                           status="PENDING"),
             "tone": "pending" if received["pending"] else "", "note": "Accept or reject"},
        ]
    elif role == ROLE_DISTRIBUTOR:
        stock = distributor_stock.stats(user_id)
        tiles += [
            {"label": "Total orders", "icon": "receipt",
             "value": received["total"] + placed["total"],
             "href": url_for("orders.distributor_orders"),
             "note": f"{received['total']} from dealers, {placed['total']} to manufacturers"},
            {"label": "Pending orders", "icon": "hourglass-split",
             "value": received["pending"] + placed["pending"],
             "href": url_for("orders.distributor_orders", status="PENDING"),
             "tone": "pending" if received["pending"] else "",
             "note": f"{received['pending']} awaiting your decision"},
            {"label": "Free stock", "icon": "box-seam", "value": stock["free"],
             "href": url_for("orders.distributor_inventory"),
             "note": f"packs ({stock['committed']} committed)"},
        ]
    else:
        tiles += [
            {"label": "Total orders", "icon": "receipt", "value": placed["total"],
             "href": url_for("orders.dealer_orders"),
             "note": f"{placed['delivered']} delivered"},
            {"label": "Pending orders", "icon": "hourglass-split", "value": placed["pending"],
             "href": url_for("orders.dealer_orders", status="PENDING"),
             "note": f"{placed['active']} accepted and on the way"},
        ]
    return tiles


def dashboard_context(role):
    """Template values for a business dashboard."""
    workspace = WORKSPACES[role]
    live = manufacturer_stats(current_user.id) if role == ROLE_MANUFACTURER else []
    live = live + order_stats(role, current_user.id)
    context = {
        "workspace_icon": workspace["icon"],
        "stats": live + [
            {"label": label, "icon": icon, "value": NOT_YET_AVAILABLE,
             "note": "Module opens in a later phase"}
            for label, icon in workspace["stats"]
        ],
        "connection": workspace["connection"],
        "sections": [
            {
                "title": s.title,
                "icon": s.icon,
                "summary": s.summary,
                "url": section_url(role, s),
                "placeholder": s.endpoint is None,
            }
            for s in workspace["sections"]
        ],
        "has_placeholders": any(s.endpoint is None for s in workspace["sections"]),
    }
    if role == ROLE_MANUFACTURER:
        from modules import production
        from modules.raw_materials import low_stock

        context["low_stock"] = low_stock(current_user.id, limit=5)
        context["charts"] = production.charts(current_user.id)
        context["recent_batches"] = production.list_batches(current_user.id)[:5]
    return context


# --- Sidebar ---------------------------------------------------------------------
def _item(label, icon, url, active=None, badge=None, soon=False):
    if active is None:
        active = request.full_path.rstrip("?") == url
    return {
        "label": label, "icon": icon, "url": url,
        "active": active, "badge": badge, "soon": soon,
    }


def sidebar_nav(pending_approvals=0):
    """Navigation groups for the signed-in user's role: [(heading, [items])]."""
    role = current_user.role
    groups = [("Overview", [
        _item("Dashboard", "speedometer2", url_for(DASHBOARD_ENDPOINTS[role])),
    ])]

    if role == ROLE_ADMIN:
        users_url = url_for("user_management.users")
        pending_url = url_for("user_management.users", status="PENDING")
        on_pending = request.full_path.rstrip("?") == pending_url
        overview_url = url_for("manufacturing_overview.index")
        quality_url = url_for("quality_overview.index")
        orders_url = url_for("orders.admin_orders")
        reset_url = url_for("data_reset.index")
        groups.append(("Administration", [
            _item("User Management", "people", users_url,
                  active=request.path.startswith(users_url) and not on_pending),
            _item("Pending Approvals", "person-check", pending_url,
                  active=on_pending, badge=pending_approvals or None),
            _item("Manufacturing Overview", "buildings", overview_url,
                  active=request.path.startswith(overview_url)),
            _item("Quality & Passports", "clipboard2-check", quality_url,
                  active=request.path.startswith(quality_url)
                  or request.path.startswith("/passports/")),
            _item("Orders & Dispatch", "receipt", orders_url,
                  active=request.path.startswith(orders_url)
                  or request.path.startswith("/orders/")),
            _item("Reset Business Data", "arrow-counterclockwise", reset_url,
                  active=request.path.startswith(reset_url)),
        ]))
    else:
        items = []
        for s in WORKSPACES[role]["sections"]:
            if not s.sidebar:
                continue
            url = section_url(role, s)
            if s.endpoint is None:
                items.append(_item(s.title, s.icon, url, soon=True))
            else:  # a built module: stay highlighted on its sub-pages too
                items.append(_item(s.title, s.icon, url,
                                   active=request.path.startswith(url)))
        groups.append((f"{current_user.role_label} modules", items))

    groups.append(("Account", [
        _item("My Profile", "person-circle", url_for("profile.view"),
              active=request.path in (url_for("profile.view"), url_for("profile.edit"))),
        _item("Change Password", "key", url_for("profile.change_password")),
    ]))
    return groups


# --- Placeholder pages -------------------------------------------------------------
def _register_placeholder_route(role):
    workspace = WORKSPACES[role]
    placeholders = {s.slug: s for s in workspace["sections"] if s.endpoint is None}

    @role_required(role)
    def section(slug):
        if slug not in placeholders:
            abort(404)
        return render_template(
            "dashboards/section_placeholder.html", section=placeholders[slug]
        )

    workspace_bp.add_url_rule(
        f"/{workspace['prefix']}/<slug>",
        endpoint=f"{workspace['prefix']}_section",
        view_func=section,
    )


for _role in BUSINESS_ROLES:
    _register_placeholder_route(_role)

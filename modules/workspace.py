"""Business workspaces: what each dashboard shows and the sidebar navigation.

Each business role has a short list of modules (the sidebar and the dashboard
buttons) and a few key figures read live from MySQL. Modules that combine two
pages (for example Orders & Dispatch) list the second page as a sub-link.
"""
from collections import namedtuple

from flask import request, url_for
from flask_login import current_user

from modules.role_management import (
    DASHBOARD_ENDPOINTS,
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
)

# A module in the sidebar and on the dashboard. A module made of several
# pages lists them all in ``pages`` as (title, endpoint) pairs, its own page
# first: it stays highlighted on each of them and shows them as sub-links
# while it is open.
Section = namedtuple("Section", "title icon summary endpoint pages", defaults=((),))

WORKSPACES = {
    ROLE_MANUFACTURER: {
        "icon": "buildings",
        "sections": (
            Section("Raw Materials", "droplet-half",
                    "Materials, suppliers, purchases and stock levels.",
                    "raw_materials.index"),
            Section("Formulations", "eyedropper",
                    "Paint recipes and the products they make.",
                    "formulations.index",
                    (("Formulations", "formulations.index"), ("Paint Products", "products.index"))),
            Section("Production & Cost", "gear-wide-connected",
                    "Make paint batches from a formulation; raw material and bucket costs.",
                    "production.index",
                    (("Batches", "production.index"), ("Production Costs", "costs.index"))),
            Section("Quality Control", "clipboard2-check",
                    "Test and approve finished batches before packing.",
                    "quality.index"),
            Section("Packaging", "box2",
                    "Pack produced paint into 1, 2, 4, 10 and 20 L buckets.",
                    "packaging.index",
                    (("Packaging", "packaging.index"),
                     ("History & Reports", "packaging.history_page"))),
            Section("Inventory", "box-seam",
                    "Raw material and finished paint stock.",
                    "inventory.index"),
            Section("QR Paint Passport", "qr-code",
                    "QR codes for quality-approved batches.",
                    "passports.index"),
            Section("Orders & Dispatch", "receipt",
                    "Dealer orders and their shipments.",
                    "orders.manufacturer_orders",
                    (("Orders", "orders.manufacturer_orders"),
                     ("Dispatches", "orders.manufacturer_dispatches"),
                     ("Dealer Receivables", "receivables.index"),
                     ("Returns", "returns.index"))),
            Section("Operating Expenses", "lightning-charge",
                    "Labour, electricity and water charges, weekly or monthly.",
                    "operating_expenses.labour",
                    (("Labour Charges", "operating_expenses.labour"),
                     ("Electricity Charges", "operating_expenses.electricity"),
                     ("Water Charges", "operating_expenses.water"),
                     ("Expense History", "operating_expenses.history"))),
            Section("Profit & Loss", "cash-coin",
                    "Profit and loss on paint sold to dealers, after operating expenses.",
                    "manufacturer_profit.index"),
            Section("Reports", "graph-up-arrow",
                    "Production, stock, order and sales reports.",
                    "reports.index"),
        ),
    },
    ROLE_DISTRIBUTOR: {
        "icon": "truck",
        "sections": (
            Section("Available Stock", "box-seam",
                    "Your paint stock and prices for customers.",
                    "orders.distributor_inventory"),
            Section("Inventory", "boxes",
                    "Paint you can sell: batches, bucket sizes and litres.",
                    "orders.distributor_stock_list"),
            Section("Orders", "receipt",
                    "Order from manufacturers and handle customer orders.",
                    "orders.distributor_orders"),
            Section("Dispatches", "truck",
                    "Send customer orders and follow deliveries to you.",
                    "orders.distributor_deliveries"),
            Section("Payments", "credit-card",
                    "Pay manufacturers, see customer payments, receipts and refunds.",
                    "payments.history",
                    (("Payments", "payments.history"),
                     ("Invoices to pay", "receivables.dealer_invoices"))),
            Section("Returns", "arrow-return-left",
                    "Customer return and damage requests, and your own to manufacturers.",
                    "returns.index"),
            Section("My Customers", "people",
                    "Customers who have ordered from you.",
                    "orders.distributor_customers"),
            Section("QR Scanner", "qr-code-scan",
                    "Scan a paint QR code to check its batch.",
                    "passports.distributor_lookup"),
            Section("Reports", "graph-up-arrow",
                    "Purchase, sales, stock and delivery reports.",
                    "reports.index"),
        ),
    },
    ROLE_DEALER: {
        "icon": "shop",
        "sections": (
            Section("Browse Products", "palette",
                    "Paint that dealers have in stock, with prices.",
                    "orders.dealer_products"),
            Section("My Orders", "receipt",
                    "Your orders, invoices and reorders.",
                    "orders.dealer_orders"),
            Section("Payments", "credit-card",
                    "Your payments, receipts and refunds.",
                    "payments.history"),
            Section("Returns", "arrow-return-left",
                    "Return unwanted or damaged paint from a delivered order.",
                    "returns.index"),
            Section("Track Orders", "truck",
                    "Where each order is: Pending, Confirmed, Dispatched, Delivered.",
                    "orders.dealer_tracking"),
            Section("Scan QR Code", "qr-code-scan",
                    "Scan a paint QR code to check it is genuine.",
                    "passports.dealer_lookup"),
            Section("Notifications", "bell",
                    "Order confirmations, dispatches and deliveries.",
                    "orders.dealer_notifications"),
        ),
    },
}


def _tile(label, icon, value, href, note=None, tone=""):
    return {"label": label, "icon": icon, "value": value, "href": href,
            "note": note, "tone": tone}


def key_figures(role, user_id):
    """The four key numbers on a business dashboard, counted from MySQL."""
    from modules import distributor_stock, orders

    if role == ROLE_MANUFACTURER:
        from modules import inventory, production, raw_materials

        stock = inventory.stats(user_id)
        batches = production.stats(user_id)
        received = orders.stats_as_supplier(user_id)
        low = raw_materials.stats(user_id)["low_stock"]
        return [
            _tile("Finished paint stock", "box-seam", stock["finished_goods_packs"],
                  url_for("inventory.finished_goods"),
                  f"packs available ({stock['finished_goods_reserved']} reserved)"),
            _tile("Batches in progress", "gear-wide-connected", batches["ongoing"],
                  url_for("production.index", status="IN_PROGRESS"),
                  f"{batches['completed']} completed in total"),
            _tile("Orders awaiting decision", "hourglass-split", received["pending"],
                  url_for("orders.manufacturer_orders", status="PENDING"),
                  f"{received['active']} accepted and in progress",
                  "pending" if received["pending"] else ""),
            _tile("Low-stock materials", "exclamation-triangle", low,
                  url_for("raw_materials.index", stock="low"),
                  "At or below minimum level", "pending" if low else ""),
        ]
    if role == ROLE_DISTRIBUTOR:
        stock = distributor_stock.stats(user_id)
        received = orders.stats_as_supplier(user_id)
        placed = orders.stats_as_buyer(user_id)
        return [
            _tile("Available stock", "box-seam", stock["free"],
                  url_for("orders.distributor_inventory"),
                  f"packs free ({stock['committed']} reserved)"),
            _tile("New customer orders", "hourglass-split", received["pending"],
                  url_for("orders.distributor_orders", status="PENDING"),
                  "Accept or reject", "pending" if received["pending"] else ""),
            _tile("Customer orders to deliver", "truck", received["active"],
                  url_for("orders.distributor_deliveries"), "Accepted, not yet delivered"),
            _tile("Orders from manufacturers", "receipt",
                  placed["pending"] + placed["active"],
                  url_for("orders.distributor_orders"), "Placed, not yet delivered"),
        ]
    placed = orders.stats_as_buyer(user_id)
    return [
        _tile("Total orders", "receipt", placed["total"], url_for("orders.dealer_orders"),
              "All orders you have placed"),
        _tile("Pending orders", "hourglass-split", placed["pending"],
              url_for("orders.dealer_orders", status="PENDING"), "Waiting for the dealer"),
        _tile("Orders on the way", "truck", placed["dispatched"],
              url_for("orders.dealer_tracking"), "Dispatched, not yet delivered"),
        _tile("Delivered", "check2-square", placed["delivered"],
              url_for("orders.dealer_orders", status="DELIVERED"), tone="approved"),
    ]


def dashboard_context(role):
    """Template values for a business dashboard."""
    context = {
        "workspace_icon": WORKSPACES[role]["icon"],
        "stats": key_figures(role, current_user.id),
        "sections": [
            {"title": s.title, "icon": s.icon, "summary": s.summary, "url": url_for(s.endpoint)}
            for s in WORKSPACES[role]["sections"]
        ],
    }
    context["recent"] = recent_panels(role, current_user.id)
    if role == ROLE_MANUFACTURER:
        from modules.raw_materials import low_stock

        context["low_stock"] = low_stock(current_user.id, limit=3)
    if role == ROLE_DISTRIBUTOR:
        from modules.receivables import dealer_outstanding

        context["outstanding"] = dealer_outstanding(current_user.id)
        from modules.distributor_stock import profit

        context["profit"] = profit(current_user.id)
    return context


def recent_panels(role, user_id, limit=5):
    """The short "recent" lists under the key figures of a business dashboard."""
    from modules import orders

    if role == ROLE_MANUFACTURER:
        from modules import production

        return [
            {"title": "Recent production batches", "kind": "batches",
             "url": url_for("production.index"),
             "rows": production.list_batches(user_id, limit=limit)},
            {"title": "Recent orders from dealers", "kind": "orders",
             "perspective": "supplier", "url": url_for("orders.manufacturer_orders"),
             "rows": orders.list_orders(supplier_id=user_id, limit=limit)},
        ]
    if role == ROLE_DISTRIBUTOR:
        return [{"title": "Recent transactions", "kind": "activity",
                 "url": url_for("orders.distributor_orders"),
                 "rows": orders.recent_activity(limit=8, user_id=user_id)}]
    return [{"title": "Recent orders", "kind": "orders", "perspective": "buyer",
             "url": url_for("orders.dealer_orders"),
             "rows": orders.list_orders(buyer_id=user_id, limit=limit)}]


# --- Sidebar ---------------------------------------------------------------------
def _item(label, icon, url, active=None, badge=None, children=()):
    if active is None:
        active = request.full_path.rstrip("?") == url
    return {"label": label, "icon": icon, "url": url, "active": active,
            "badge": badge, "children": list(children)}


def _section_item(section):
    url = url_for(section.endpoint)
    pages = [(title, url_for(endpoint)) for title, endpoint in section.pages] or [(None, url)]
    active = any(request.path.startswith(u) for _, u in pages)
    children = []
    if active and section.pages:
        children = [{"label": title, "url": u, "active": request.path.startswith(u)}
                    for title, u in pages]
    return _item(section.title, section.icon, url, active=active, children=children)


def sidebar_nav(pending_approvals=0):
    """Navigation groups for the signed-in user's role: [(heading, [items])]."""
    role = current_user.role
    groups = [("Overview", [
        _item("Dashboard", "speedometer2", url_for(DASHBOARD_ENDPOINTS[role])),
    ])]

    if role == ROLE_ADMIN:
        users_url = url_for("user_management.users")
        reset_url = url_for("data_reset.index")
        reports_url = url_for("reports.index")
        groups.append(("Administration", [
            _item("User Management", "people", users_url,
                  active=request.path.startswith(users_url),
                  badge=pending_approvals or None),
            _item("Reports & Analytics", "graph-up-arrow", reports_url,
                  active=request.path.startswith(reports_url)),
            _item("Support Tickets", "life-preserver", url_for("support.admin_index"),
                  active=request.path.startswith(url_for("support.admin_index"))),
            _item("Reset Business Data", "arrow-counterclockwise", reset_url,
                  active=request.path.startswith(reset_url)),
        ]))
    else:
        groups.append(("Modules", [_section_item(s) for s in WORKSPACES[role]["sections"]]))

    groups.append(("Account", [
        _item("My Profile", "person-circle", url_for("profile.view"),
              active=request.path in (url_for("profile.view"), url_for("profile.edit"))),
        _item("Change Password", "key", url_for("profile.change_password")),
        *([_item("Contact Support", "life-preserver", url_for("support.index"),
                 active=request.path.startswith(url_for("support.index")))]
          if role != ROLE_ADMIN else []),
        dict(_item("Logout", "box-arrow-right", url_for("auth.logout"), active=False),
             post=True),
    ]))
    return groups

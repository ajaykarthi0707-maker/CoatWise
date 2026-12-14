"""Phase 2 workspaces: what each business dashboard shows, the sidebar
navigation, and the placeholder pages for modules that arrive in later phases.

No manufacturing, ordering or inventory logic lives here - only navigation.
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
Section = namedtuple("Section", "slug title icon summary endpoint", defaults=(None,))

# The modules that own these numbers are built in later phases, so every
# business counter starts at zero. Nothing here is an estimate.
NOT_YET_AVAILABLE = 0

WORKSPACES = {
    ROLE_MANUFACTURER: {
        "prefix": "manufacturer",
        "icon": "buildings",
        "stats": (
            ("Distributors connected", "diagram-3"),
            ("Paint products", "palette"),
            ("Production batches", "boxes"),
        ),
        "connection": None,
        "sections": (
            Section("products", "Product Management", "palette",
                    "Create and maintain your paint product catalogue."),
            Section("production", "Production Management", "gear-wide-connected",
                    "Plan and track production batches."),
            Section("raw-materials", "Raw Material Management", "droplet-half",
                    "Track pigments, binders, solvents and other raw materials."),
            Section("quality-control", "Quality Control", "clipboard2-check",
                    "Record quality tests for each production batch."),
            Section("distributors", "Distributor Management", "diagram-3",
                    "Connect with distributors and manage those relationships."),
            Section("orders", "Order Management", "receipt",
                    "Receive and process orders from distributors."),
        ),
    },
    ROLE_DISTRIBUTOR: {
        "prefix": "distributor",
        "icon": "truck",
        "stats": (
            ("Dealers", "shop"),
            ("Total orders", "receipt"),
            ("Pending orders", "hourglass-split"),
        ),
        "connection": ("Connected manufacturer", "buildings"),
        "sections": (
            Section("manufacturers", "Manufacturer Connections", "buildings",
                    "Connect with the manufacturers that supply you."),
            Section("dealers", "Dealer Management", "shop",
                    "Manage the dealers you supply."),
            Section("inventory", "Inventory", "box-seam",
                    "Track the stock held in your warehouses."),
            Section("orders", "Orders", "receipt",
                    "Place orders with manufacturers and receive orders from dealers."),
            Section("deliveries", "Deliveries", "truck",
                    "Schedule and track deliveries."),
            Section("payments", "Payments", "credit-card",
                    "Record and follow up payments."),
        ),
    },
    ROLE_DEALER: {
        "prefix": "dealer",
        "icon": "shop",
        "stats": (
            ("Total orders", "receipt"),
            ("Pending orders", "hourglass-split"),
        ),
        "connection": ("Connected distributor", "truck"),
        "sections": (
            Section("products", "Browse Paint Products", "palette",
                    "Browse the paint products available to you."),
            Section("place-order", "Place Orders", "cart-plus",
                    "Order paint from your distributor."),
            Section("order-history", "Order History", "clock-history",
                    "Review your past orders."),
            Section("inventory", "Inventory", "box-seam",
                    "Track the stock in your shop."),
            Section("paint-passport", "Digital Paint Passport", "qr-code",
                    "Look up the origin and quality record of a paint batch."),
            Section("profile", "Profile Management", "person-gear",
                    "View and update your profile.", "profile.view"),
        ),
    },
}


def section_url(role, section):
    if section.endpoint:
        return url_for(section.endpoint)
    return url_for(f"workspace.{WORKSPACES[role]['prefix']}_section", slug=section.slug)


def dashboard_context(role):
    """Template values for a business dashboard."""
    workspace = WORKSPACES[role]
    return {
        "workspace_icon": workspace["icon"],
        "stats": [
            {"label": label, "icon": icon, "value": NOT_YET_AVAILABLE}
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
    }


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
        groups.append(("Administration", [
            _item("User Management", "people", users_url,
                  active=request.path.startswith(users_url) and not on_pending),
            _item("Pending Approvals", "person-check", pending_url,
                  active=on_pending, badge=pending_approvals or None),
        ]))
    else:
        groups.append((f"{current_user.role_label} modules", [
            _item(s.title, s.icon, section_url(role, s), soon=s.endpoint is None)
            for s in WORKSPACES[role]["sections"]
            if s.endpoint is None
        ]))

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

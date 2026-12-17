"""Phase 7 - Reports & Analytics.

Every figure is compared with the MySQL records it is calculated from (the
complete demo business from `flask seed-demo`), and the date ranges, role
isolation, exports, empty data, a large data set and read-only access are
checked. Run with:  python -m pytest -v tests/test_phase7.py
"""
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO

import pytest

from database import db
from modules import data_reset, demo_data, reports
from tests.conftest import ADMIN_EMAIL, PASSWORD
from tests.test_phase3 import _sign_in, maker  # noqa: F401  (fixture)

SECTIONS = {
    "MANUFACTURER": ["Production Analytics", "Raw Material Analytics",
                     "Quality Control Analytics", "Order Analytics", "Inventory Analytics",
                     "Dispatch Analytics"],
    "DISTRIBUTOR": ["Purchase Analytics", "Sales Analytics", "Inventory Analytics",
                    "Order Analytics", "Dispatch & Delivery Analytics"],
    "DEALER": ["Purchase Analytics", "Order Analytics", "Inventory Analytics",
               "Purchase Trends"],
    "ADMIN": ["Business Overview", "Production Overview", "Sales & Order Overview",
              "Inventory Overview", "Dispatch Overview"],
}
NOT_VALUE = "o.status NOT IN ('REJECTED', 'CANCELLED')"


# --- Fixtures and helpers -------------------------------------------------------------------
@pytest.fixture()
def demo(app, actions):
    """The demo business, with a signed-in client for each demo role and the Admin."""
    result = app.test_cli_runner().invoke(args=["seed-demo"])
    assert result.exit_code == 0, result.output
    actions.create_admin()
    clients = {}
    for role, user in demo_data.DEMO_USERS.items():
        clients[role] = app.test_client()
        assert actions.login(user["email"], role, password=demo_data.DEMO_PASSWORD,
                             client=clients[role]).status_code == 302
    clients["ADMIN"] = app.test_client()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=clients["ADMIN"]).status_code == 302
    with app.app_context():
        ids = demo_data.demo_user_ids()
    return clients, ids


def report(client, **args):
    response = client.get("/api/reports", query_string={"period": "all", **args})
    assert response.status_code == 200, response.get_json()
    return response.get_json()["data"]


def sec(data, sid):
    return next(s for s in data["sections"] if s["id"] == sid)


def kpis(data, sid):
    return {k["label"]: k for k in sec(data, sid)["kpis"]}


def raw(data, sid, label):
    return kpis(data, sid)[label]["raw"]


def tab(data, sid, tid):
    return next(t for t in sec(data, sid)["tables"] if t["id"] == tid)


def one(app, sql, params=()):
    with app.app_context():
        row = db.query_one(sql, params)
        return list(row.values())[0]


def rows(app, sql, params=()):
    with app.app_context():
        return db.query_all(sql, params)


def status_counts(app, column, user_id):
    return {r["status"]: r["n"] for r in rows(
        app, f"SELECT status, COUNT(*) AS n FROM orders o WHERE {column} = %s GROUP BY status",
        (user_id,))}


def order_value(app, column, user_id):
    return float(one(app, f"SELECT COALESCE(SUM(total_amount), 0) FROM orders o "
                          f"WHERE {column} = %s AND {NOT_VALUE}", (user_id,)))


# --- Pages, navigation and access -----------------------------------------------------------
def test_every_role_has_its_own_reports_page_and_sidebar_link(demo):
    clients, _ = demo
    for role, client in clients.items():
        dashboard = client.get("/dashboard", follow_redirects=True).get_data(as_text=True)
        label = "Reports &amp; Analytics" if role == "ADMIN" else ">Reports<"
        if role == "DEALER":
            # The customer sidebar has no Reports link; the page itself still opens.
            assert 'href="/reports"' not in dashboard, role
        else:
            assert 'href="/reports"' in dashboard and label in dashboard, role
        page = client.get("/reports?period=all")
        html = page.get_data(as_text=True)
        assert page.status_code == 200, role
        for title in SECTIONS[role]:
            assert title.replace("&", "&amp;") in html, (role, title)
        assert [s["title"] for s in report(client)["sections"]] == SECTIONS[role]
        # Strict CSP: no inline scripts; chart data travels in data attributes.
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), role
        for config in re.findall(r"data-report-chart='([^']*)'", html):
            assert "&lt;" not in config


def test_reports_need_a_signed_in_user(app, client, demo):
    for path in ("/reports", "/reports/export.pdf", "/reports/export.xlsx"):
        response = client.get(path)
        assert response.status_code == 302 and "/login" in response.location, path
    assert client.get("/api/reports").status_code == 401
    clients, _ = demo
    assert clients["DEALER"].get("/reports/export.csv").status_code == 404
    # Read-only: there is nothing to post to.
    for path in ("/reports", "/api/reports", "/reports/export.pdf"):
        assert clients["ADMIN"].post(path).status_code in (400, 405), path


def test_viewing_and_exporting_reports_changes_no_record(app, demo):
    clients, _ = demo
    with app.app_context():
        before = data_reset.table_counts(data_reset.business_tables() + ["users"])
    for client in clients.values():
        for path in ("/reports?period=all", "/reports/export.pdf?period=all",
                     "/reports/export.xlsx?period=all", "/api/reports?period=this_year"):
            assert client.get(path).status_code == 200, path
    with app.app_context():
        assert data_reset.table_counts(data_reset.business_tables() + ["users"]) == before


# --- Accuracy against MySQL -----------------------------------------------------------------
def test_manufacturer_figures_match_the_database(app, demo):
    clients, ids = demo
    mid = ids["MANUFACTURER"]
    data = report(clients["MANUFACTURER"])

    completed = rows(app, "SELECT unit, COUNT(*) AS n, SUM(actual_quantity) AS q FROM "
                          "production_batches WHERE manufacturer_id = %s AND status = 'COMPLETED' "
                          "GROUP BY unit", (mid,))
    assert raw(data, "production", "Completed Batches") == sum(r["n"] for r in completed) == 7
    assert kpis(data, "production", )["Total Production"]["value"] == reports.qty_text(
        reports.base_totals(completed, qty="q"))
    assert raw(data, "production", "Ongoing Batches") == one(
        app, "SELECT COUNT(*) FROM production_batches WHERE manufacturer_id = %s "
             "AND status = 'IN_PROGRESS'", (mid,))
    batches = tab(data, "production", "production-batches")
    assert len(batches["rows"]) == 7
    by_period = tab(data, "production", "production-by-period")
    assert by_period["totals"]["batches"] == 7
    assert sum(r["batches"] for r in by_period["rows"]) == 7
    trend = next(c for c in sec(data, "production")["charts"] if c["id"] == "production-batches")
    for grain in trend["grains"].values():  # every grouping adds up to the same total
        assert sum(grain["datasets"][0]["data"]) == 7

    materials = rows(app, "SELECT COUNT(*) AS n, SUM(status = 'ACTIVE' AND minimum_stock > 0 "
                          "AND current_stock <= minimum_stock) AS low FROM raw_materials "
                          "WHERE manufacturer_id = %s", (mid,))[0]
    assert raw(data, "raw-materials", "Total Raw Materials") == materials["n"]
    assert raw(data, "raw-materials", "Low-stock Materials") == int(materials["low"] or 0)
    assert len(tab(data, "raw-materials", "material-low-stock")["rows"]) == int(materials["low"] or 0)
    cost = one(app, "SELECT SUM(material_cost) FROM production_consumption WHERE "
                    "manufacturer_id = %s AND deducted_at IS NOT NULL", (mid,))
    assert tab(data, "raw-materials", "material-consumption")["totals"]["cost"] == float(cost)
    assert len(tab(data, "raw-materials", "material-movements")["rows"]) == one(
        app, "SELECT COUNT(*) FROM inventory_transactions WHERE manufacturer_id = %s "
             "AND item_type = 'RAW_MATERIAL'", (mid,))

    quality = {r["status"]: r["n"] for r in rows(
        app, "SELECT status, COUNT(*) AS n FROM quality_tests WHERE manufacturer_id = %s "
             "GROUP BY status", (mid,))}
    assert quality == {"PASSED": 4, "FAILED": 1, "IN_PROGRESS": 1}
    assert raw(data, "quality", "Batches Tested") == 5
    assert raw(data, "quality", "Approved Batches") == 4
    assert raw(data, "quality", "Rejected Batches") == 1
    assert raw(data, "quality", "Pass Rate") == 80.0
    assert raw(data, "quality", "Failure Rate") == 20.0
    assert raw(data, "quality", "Tests in Progress") == 1

    orders = status_counts(app, "supplier_id", mid)
    assert raw(data, "orders", "Total Orders Received") == sum(orders.values())
    assert raw(data, "orders", "Pending") == orders.get("PENDING", 0)
    assert raw(data, "orders", "Delivered") == orders.get("DELIVERED", 0)
    groups = ("Pending", "Accepted", "Dispatched", "Delivered", "Rejected", "Cancelled")
    assert sum(raw(data, "orders", g) for g in groups) == sum(orders.values())  # no double count
    assert raw(data, "orders", "Total Order Value") == order_value(app, "supplier_id", mid)
    monthly = tab(data, "orders", "orders-monthly")
    assert monthly["totals"]["orders"] == sum(orders.values())
    assert monthly["totals"]["value"] == order_value(app, "supplier_id", mid)

    stock = rows(app, "SELECT SUM(quantity_available) AS free, SUM(quantity_reserved) AS res "
                      "FROM finished_goods_inventory WHERE manufacturer_id = %s", (mid,))[0]
    assert raw(data, "inventory", "Free Stock") == int(stock["free"])
    assert raw(data, "inventory", "Reserved Stock") == int(stock["res"])
    assert raw(data, "inventory", "Total Available Stock") == int(stock["free"] + stock["res"])
    assert tab(data, "inventory", "inventory-products")["totals"]["free"] == int(stock["free"])

    dispatches = {r["status"]: r["n"] for r in rows(
        app, "SELECT status, COUNT(*) AS n FROM dispatches WHERE supplier_id = %s "
             "GROUP BY status", (mid,))}
    assert raw(data, "dispatch", "Total Dispatches") == sum(dispatches.values())
    assert raw(data, "dispatch", "Delivered") == dispatches.get("DELIVERED", 0)
    assert raw(data, "dispatch", "In Transit") == dispatches.get("IN_TRANSIT", 0)
    assert len(tab(data, "dispatch", "dispatch-list")["rows"]) == sum(dispatches.values())


def test_distributor_figures_match_the_database(app, demo):
    clients, ids = demo
    did = ids["DISTRIBUTOR"]
    data = report(clients["DISTRIBUTOR"])
    bought, sold = status_counts(app, "buyer_id", did), status_counts(app, "supplier_id", did)
    assert raw(data, "purchases", "Total Purchases") == sum(bought.values())
    assert raw(data, "purchases", "Total Purchase Value") == order_value(app, "buyer_id", did)
    assert raw(data, "sales", "Orders from Customers") == sum(sold.values())
    assert raw(data, "sales", "Total Sales Value") == order_value(app, "supplier_id", did)
    packs = one(app, "SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i JOIN orders o "
                     f"ON o.id = i.order_id WHERE o.supplier_id = %s AND {NOT_VALUE}", (did,))
    assert raw(data, "sales", "Packs Sold") == int(packs)
    dealers = tab(data, "sales", "sales-dealers")
    assert dealers["totals"]["orders"] == sum(sold.values())
    makers = tab(data, "purchases", "purchases-manufacturers")
    assert [r["company_name"] for r in makers["rows"]] == [
        demo_data.DEMO_USERS["MANUFACTURER"]["company_name"]]

    stock = rows(app, "SELECT SUM(quantity_available) AS free, SUM(quantity_reserved) AS res "
                      "FROM distributor_stock WHERE distributor_id = %s", (did,))[0]
    assert (int(stock["free"]), int(stock["res"])) == (18, 2)  # the demo data's stock
    assert raw(data, "inventory", "Free Inventory") == 18
    assert raw(data, "inventory", "Reserved Inventory") == 2
    assert raw(data, "inventory", "Total Available Inventory") == 20
    low = rows(app, "SELECT product_id, pack_size, SUM(quantity_available) AS free FROM "
                    "distributor_stock WHERE distributor_id = %s GROUP BY product_id, pack_size "
                    "HAVING free <= %s", (did, reports.LOW_STOCK_PACKS))
    assert raw(data, "inventory", "Low-stock Products") == len(low)
    assert len(tab(data, "inventory", "dstock-movements")["rows"]) == one(
        app, "SELECT COUNT(*) FROM distributor_stock_movements WHERE distributor_id = %s", (did,))

    assert raw(data, "orders", "Orders Placed") == sum(bought.values())
    assert raw(data, "orders", "Orders Received") == sum(sold.values())
    assert raw(data, "orders", "Completed Orders") == bought.get("DELIVERED", 0) + sold.get(
        "DELIVERED", 0)
    incoming = one(app, "SELECT COUNT(*) FROM dispatches d JOIN orders o ON o.id = d.order_id "
                        "WHERE o.buyer_id = %s", (did,))
    outgoing = one(app, "SELECT COUNT(*) FROM dispatches WHERE supplier_id = %s", (did,))
    assert raw(data, "deliveries", "Incoming Deliveries") == incoming
    assert raw(data, "deliveries", "Outgoing Dispatches") == outgoing
    assert len(tab(data, "deliveries", "deliveries-list")["rows"]) == incoming + outgoing


def test_dealer_figures_match_the_database_and_nothing_is_invented(app, demo):
    clients, ids = demo
    did = ids["DEALER"]
    data = report(clients["DEALER"])
    placed = status_counts(app, "buyer_id", did)
    assert raw(data, "purchases", "Total Purchases") == sum(placed.values())
    assert raw(data, "purchases", "Total Purchase Value") == order_value(app, "buyer_id", did)
    assert raw(data, "orders", "Total Orders Placed") == sum(placed.values())
    assert raw(data, "orders", "Delivered") == placed.get("DELIVERED", 0)
    assert raw(data, "orders", "Dispatched") == placed.get("DISPATCHED", 0) + placed.get(
        "IN_TRANSIT", 0)
    received = one(app, "SELECT COALESCE(SUM(di.quantity), 0) FROM dispatch_items di "
                        "JOIN dispatches d ON d.id = di.dispatch_id JOIN orders o "
                        "ON o.id = d.order_id WHERE d.status = 'DELIVERED' AND o.buyer_id = %s",
                   (did,))
    assert raw(data, "inventory", "Total Received Stock") == int(received) > 0
    inventory = kpis(data, "inventory")
    assert inventory["Available Stock"]["value"] == "Not tracked"
    assert inventory["Sold Stock"]["value"] == "Not tracked"
    assert inventory["Available Stock"]["raw"] is None
    assert any("not built yet" in n for n in sec(data, "inventory")["notes"])
    assert tab(data, "purchases", "purchases-distributors")["rows"][0]["company_name"] == \
        demo_data.DEMO_USERS["DISTRIBUTOR"]["company_name"]


def test_admin_sees_the_whole_business(app, demo):
    clients, ids = demo
    data = report(clients["ADMIN"])
    roles = {r["role"]: r["n"] for r in rows(app, "SELECT role, COUNT(*) AS n FROM users "
                                                  "GROUP BY role")}
    assert raw(data, "overview", "Manufacturers") == roles["MANUFACTURER"]
    assert raw(data, "overview", "Dealers") == roles["DISTRIBUTOR"]
    assert raw(data, "overview", "Customers") == roles["DEALER"]
    assert raw(data, "overview", "Registered Users") == sum(roles.values())
    assert raw(data, "overview", "Total Orders") == one(app, "SELECT COUNT(*) FROM orders") == 12
    assert raw(data, "overview", "Total Dispatches") == one(app, "SELECT COUNT(*) FROM dispatches")
    orders = kpis(data, "orders")
    expected = {"Pending": 2, "Accepted": 2, "Dispatched": 2, "Delivered": 4, "Rejected": 1,
                "Cancelled": 1}
    assert {g: orders[g]["raw"] for g in expected} == expected
    assert orders["Total Order Value"]["raw"] == float(one(
        app, f"SELECT SUM(total_amount) FROM orders o WHERE {NOT_VALUE}"))
    status_chart = next(c for c in sec(data, "orders")["charts"] if c["id"] == "orders-status")
    assert sum(status_chart["datasets"][0]["data"]) == 12
    assert tab(data, "orders", "orders-dealers")["totals"]["orders"] == one(
        app, "SELECT COUNT(*) FROM orders WHERE order_type = 'DEALER_PURCHASE'")
    assert tab(data, "orders", "orders-manufacturers")["totals"]["orders"] == one(
        app, "SELECT COUNT(*) FROM orders WHERE order_type = 'DISTRIBUTOR_PURCHASE'")
    assert tab(data, "production", "production-manufacturers")["totals"]["batches"] == one(
        app, "SELECT COUNT(*) FROM production_batches WHERE status = 'COMPLETED'")
    assert raw(data, "production", "Approved Batches") == 4
    fg = rows(app, "SELECT SUM(quantity_available) AS f, SUM(quantity_reserved) AS r "
                   "FROM finished_goods_inventory")[0]
    ds = rows(app, "SELECT SUM(quantity_available) AS f, SUM(quantity_reserved) AS r "
                   "FROM distributor_stock")[0]
    assert raw(data, "inventory", "Manufacturer Inventory") == int(fg["f"] + fg["r"])
    assert raw(data, "inventory", "Dealer Inventory") == int(ds["f"] + ds["r"])
    assert raw(data, "inventory", "Reserved Stock") == int(fg["r"] + ds["r"])
    assert raw(data, "inventory", "Available Stock") == int(fg["f"] + ds["f"])
    assert raw(data, "inventory", "Low-stock Raw Materials") == one(
        app, "SELECT COUNT(*) FROM raw_materials WHERE status = 'ACTIVE' AND minimum_stock > 0 "
             "AND current_stock <= minimum_stock")


def test_each_role_sees_only_its_own_records(app, actions, client, maker, demo):
    clients, ids = demo
    from tests.test_phase6 import stocked
    product, _, _ = stocked(client)  # another manufacturer's own production
    own = report(client)
    assert raw(own, "production", "Completed Batches") == 1
    assert [r["product_name"] for r in tab(own, "production", "production-batches")["rows"]] == [
        product["product_name"]]
    assert raw(own, "orders", "Total Orders Received") == 0
    demo_maker = report(clients["MANUFACTURER"])
    assert product["product_code"] not in {
        r["product_code"] for r in tab(demo_maker, "production", "production-products")["rows"]}
    assert raw(demo_maker, "production", "Completed Batches") == 7
    # The Admin sees both.
    admin = report(clients["ADMIN"])
    assert raw(admin, "production", "Completed Batches") == 8

    other_dealer = app.test_client()
    _sign_in(actions, "DEALER", "dealer2@example.com", client=other_dealer)
    empty = report(other_dealer)
    assert raw(empty, "purchases", "Total Purchases") == 0
    assert tab(empty, "orders", "orders-list")["rows"] == []
    dealer_orders = {r["order_number"] for r in tab(report(clients["DEALER"]), "orders",
                                                     "orders-list")["rows"]}
    distributor_purchases = {r["order_number"] for r in rows(
        app, "SELECT order_number FROM orders WHERE buyer_id = %s", (ids["DISTRIBUTOR"],))}
    assert dealer_orders and not dealer_orders & distributor_purchases


# --- Date ranges ----------------------------------------------------------------------------
@pytest.mark.parametrize("key, start, end", [
    ("today", date(2026, 3, 15), date(2026, 3, 15)),
    ("7d", date(2026, 3, 9), date(2026, 3, 15)),
    ("30d", date(2026, 2, 14), date(2026, 3, 15)),
    ("this_month", date(2026, 3, 1), date(2026, 3, 15)),
    ("prev_month", date(2026, 2, 1), date(2026, 2, 28)),
    ("this_year", date(2026, 1, 1), date(2026, 3, 15)),
    ("all", reports.EARLIEST, date(2026, 3, 15)),
])
def test_date_ranges(key, start, end):
    period = reports.parse_period({"period": key}, today=date(2026, 3, 15))
    assert (period.key, period.start, period.end, period.error) == (key, start, end, None)
    assert period.end_dt == datetime.combine(end + timedelta(days=1), datetime.min.time())


def test_custom_and_invalid_date_ranges():
    today = date(2026, 3, 15)
    custom = reports.parse_period({"period": "custom", "from": "2025-12-01", "to": "2026-01-31"},
                                  today=today)
    assert (custom.start, custom.end, custom.error) == (date(2025, 12, 1), date(2026, 1, 31), None)
    assert custom.args() == {"period": "custom", "from": "2025-12-01", "to": "2026-01-31"}
    leap = reports.parse_period({"period": "prev_month"}, today=date(2024, 3, 10))
    assert (leap.start, leap.end) == (date(2024, 2, 1), date(2024, 2, 29))
    for args in ({"period": "custom", "from": "2026-02-01"},
                 {"period": "custom", "from": "2026-02-10", "to": "2026-02-01"},
                 {"period": "custom", "from": "not-a-date", "to": "2026-02-01"},
                 {"period": "next_decade"}):
        period = reports.parse_period(args, today=today)
        assert period.error and period.key == reports.DEFAULT_PERIOD, args


def test_trends_group_records_by_day_week_month_and_year():
    period = reports.parse_period({"period": "custom", "from": "2026-01-01",
                                   "to": "2026-03-31"})
    points = [(date(2026, 1, 5), "Orders", 2), (date(2026, 1, 11), "Orders", 1),
              (date(2026, 2, 20), "Orders", 4), (date(2026, 3, 31), "Orders", 3)]
    grains, grain = reports.trend(points, period, ["Orders"])
    assert grain == "week"
    for g in ("day", "week", "month", "year"):
        assert sum(grains[g]["datasets"][0]["data"]) == 10, g
    assert len(grains["day"]["labels"]) == 90
    assert grains["month"]["labels"] == ["Jan 2026", "Feb 2026", "Mar 2026"]
    assert grains["month"]["datasets"][0]["data"] == [3, 4, 3]
    week = grains["week"]
    # 5 Jan (Monday) and 11 Jan (Sunday) fall in the same week.
    assert week["datasets"][0]["data"][week["labels"].index("Week of 05 Jan")] == 3
    everything = reports.parse_period({"period": "all"}, today=date(2026, 3, 31))
    grains, _ = reports.trend(points, everything, ["Orders"])
    assert grains["month"]["labels"][0] == "Jan 2026"  # starts at the first record


def test_the_date_filter_moves_records_in_and_out(app, demo):
    clients, ids = demo
    admin = clients["ADMIN"]
    # Move one order to a known day and look at that day only.
    day = date.today() - timedelta(days=400)
    with app.app_context():
        order = db.query_one("SELECT id, total_amount, status FROM orders WHERE status = "
                             "'DELIVERED' ORDER BY id LIMIT 1")
        db.execute("UPDATE orders SET created_at = %s WHERE id = %s",
                   (datetime.combine(day, datetime.min.time()) + timedelta(hours=23, minutes=59),
                    order["id"]))
    that_day = report(admin, period="custom", **{"from": day.isoformat(), "to": day.isoformat()})
    assert raw(that_day, "orders", "Total Orders") == 1
    assert raw(that_day, "orders", "Delivered") == 1
    assert raw(that_day, "orders", "Total Order Value") == float(order["total_amount"])
    next_day = report(admin, period="custom", **{"from": (day + timedelta(days=1)).isoformat(),
                                                  "to": (day + timedelta(days=2)).isoformat()})
    assert raw(next_day, "orders", "Total Orders") == 0
    recent = report(admin, period="this_year")
    everything = report(admin)
    assert raw(recent, "orders", "Total Orders") == 11
    assert raw(everything, "orders", "Total Orders") == 12
    # Today only: compare with MySQL directly.
    today = report(admin, period="today")
    assert raw(today, "orders", "Total Orders") == one(
        app, "SELECT COUNT(*) FROM orders WHERE DATE(created_at) = CURDATE()")
    # A wrong range is refused by the API and explained on the page.
    bad = admin.get("/api/reports?period=custom&from=2026-02-10&to=2026-02-01")
    assert bad.status_code == 400
    page = admin.get("/reports?period=custom&from=2026-02-10&to=2026-02-01")
    assert page.status_code == 200
    assert "start date must be on or before the end date" in page.get_data(as_text=True)


# --- Empty data -----------------------------------------------------------------------------
def test_reports_work_on_an_empty_database(app, actions, client, maker):
    actions.create_admin()
    admin = app.test_client()
    actions.login(ADMIN_EMAIL, "ADMIN", client=admin)
    distributor, dealer = app.test_client(), app.test_client()
    _sign_in(actions, "DISTRIBUTOR", "d@example.com", client=distributor)
    _sign_in(actions, "DEALER", "r@example.com", client=dealer)
    for c in (client, admin, distributor, dealer):
        for period in ("all", "today", "prev_month"):
            assert c.get(f"/reports?period={period}").status_code == 200
        data = report(c)
        for s in data["sections"]:
            for k in s["kpis"]:
                assert k["raw"] in (None, 0, 0.0) or k["label"] in (
                    "Manufacturers", "Dealers", "Customers", "Registered Users"), (s["id"], k)
            for chart in s["charts"]:
                assert not chart["has_data"], chart["id"]
        for fmt in ("pdf", "xlsx"):
            assert c.get(f"/reports/export.{fmt}?period=all").status_code == 200
    html = client.get("/reports").get_data(as_text=True)
    assert "No batch was completed in this period." in html
    assert raw(report(admin), "overview", "Registered Users") == 4


# --- Exports --------------------------------------------------------------------------------
def pdf_check(data):
    assert data.startswith(b"%PDF-1.4") and data.rstrip().endswith(b"%%EOF")
    start = int(re.search(rb"startxref\n(\d+)", data).group(1))
    table = data[start:].split(b"trailer")[0].split(b"\n")
    count = int(table[1].split()[1])
    offsets = [int(line[:10]) for line in table[3:3 + count - 1]]
    for number, offset in enumerate(offsets, start=1):
        assert data[offset:].startswith(b"%d 0 obj" % number)
    return data


def xlsx_sheets(data):
    book = zipfile.ZipFile(BytesIO(data))
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    for name in book.namelist():
        if name.endswith(".xml") or name.endswith(".rels"):
            ET.fromstring(book.read(name))  # every part is well-formed XML
    workbook = ET.fromstring(book.read("xl/workbook.xml"))
    names = [s.get("name") for s in workbook.find("m:sheets", ns)]
    sheets = {}
    for i, name in enumerate(names, start=1):
        root = ET.fromstring(book.read(f"xl/worksheets/sheet{i}.xml"))
        sheets[name] = [["".join(c.itertext()) for c in row] for row in root.iter(
            "{%s}row" % ns["m"])]
    return sheets


def test_pdf_and_excel_exports(app, demo):
    clients, ids = demo
    client = clients["MANUFACTURER"]
    pdf = client.get("/reports/export.pdf?period=all")
    assert pdf.mimetype == "application/pdf"
    assert pdf.headers["Content-Disposition"].startswith(
        'attachment; filename="coatwise-manufacturer-report-all-time-to-')
    body = pdf_check(pdf.data)
    assert b"(Manufacturer Reports & Analytics)" in body
    assert b"Date range: All time" in body and b"Generated:" in body
    assert b"Batch-wise production" in body and b"Rs " in body

    xlsx = client.get("/reports/export.xlsx?period=custom&from=2026-01-01&to=2026-12-31")
    assert xlsx.headers["Content-Disposition"].endswith('-20260101-20261231.xlsx"')
    sheets = xlsx_sheets(xlsx.data)
    summary = sheets["Summary"]
    assert summary[0] == ["Manufacturer Reports & Analytics"]
    assert ["Date range", "01 Jan 2026 to 31 Dec 2026"] in summary
    assert any(r and r[0] == "Generated" for r in summary)
    assert ["Production Analytics"] in summary
    batches = sheets["Batch-wise production"]
    header = batches.index(next(r for r in batches if r and r[0] == "Batch"))
    completed = one(app, "SELECT COUNT(*) FROM production_batches WHERE manufacturer_id = %s "
                         "AND status = 'COMPLETED' AND YEAR(completed_at) = 2026",
                    (ids["MANUFACTURER"],))
    data_rows = [r for r in batches[header + 1:] if r and r[0].startswith("PB-")]
    assert len(data_rows) == completed
    # Exports respect the role: the dealer's file has no order of the distributor's purchases.
    dealer = xlsx_sheets(clients["DEALER"].get("/reports/export.xlsx?period=all").data)
    text = repr(dealer)
    for row in rows(app, "SELECT order_number FROM orders WHERE buyer_id = %s",
                    (ids["DISTRIBUTOR"],)):
        assert row["order_number"] not in text
    pdf_check(clients["ADMIN"].get("/reports/export.pdf?period=today").data)


# --- Large data -----------------------------------------------------------------------------
def test_large_numbers_of_orders(app, demo):
    clients, ids = demo
    maker_id, distributor_id = ids["MANUFACTURER"], ids["DISTRIBUTOR"]
    before = report(clients["MANUFACTURER"])
    extra = 1500
    with app.app_context():
        seq = db.query_one("SELECT MAX(order_seq) AS m FROM orders WHERE supplier_id = %s",
                           (maker_id,))["m"]
        with db.get_db().cursor() as cur:
            cur.executemany(
                "INSERT INTO orders (order_number, order_seq, order_type, buyer_id, supplier_id, "
                "status, delivery_address, total_amount, created_by) VALUES "
                "(%s, %s, 'DISTRIBUTOR_PURCHASE', %s, %s, %s, 'Warehouse 4', %s, %s)",
                [(f"ORD-LOAD-{i:05d}", seq + 1 + i, distributor_id, maker_id,
                  "PENDING" if i % 3 else "REJECTED", Decimal("100.00"), distributor_id)
                 for i in range(extra)])
    started = time.perf_counter()
    after = report(clients["MANUFACTURER"])
    page = clients["MANUFACTURER"].get("/reports?period=all")
    elapsed = time.perf_counter() - started
    assert page.status_code == 200 and elapsed < 20
    rejected = len([i for i in range(extra) if i % 3 == 0])
    assert raw(after, "orders", "Total Orders Received") == raw(
        before, "orders", "Total Orders Received") + extra
    assert raw(after, "orders", "Rejected") == raw(before, "orders", "Rejected") + rejected
    assert raw(after, "orders", "Total Order Value") == pytest.approx(
        raw(before, "orders", "Total Order Value") + 100 * (extra - rejected))
    listed = tab(after, "orders", "orders-list")
    assert listed["truncated"] and len(listed["rows"]) == reports.TABLE_LIMIT
    assert "Only the latest 1000 rows are shown here" in page.get_data(as_text=True)
    sheets = xlsx_sheets(clients["MANUFACTURER"].get("/reports/export.xlsx?period=all").data)
    exported = [r for r in sheets["Orders received"] if r and r[0].startswith("ORD-")]
    assert len(exported) == raw(after, "orders", "Total Orders Received")

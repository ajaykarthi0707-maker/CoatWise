"""Manufacturer Profit: sales to dealers - manufacturing cost of the packs sold.

Expected figures are worked out by hand here from the recorded batch cost per
litre and the empty bucket's price. Run with:
    python -m pytest -v tests/test_manufacturer_profit.py
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from modules import manufacturer_profit
from modules.reports import Period
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import (PRICE_20L, TRANSPORT, act, dealer, distributor, line,  # noqa: F401
                               place, stocked)
from tests.test_refunds import receive_and_inspect
from tests.test_returns_multi import items_of, request

URL = "/manufacturer/profit"
CENT = Decimal("0.01")


def unit_cost_20l(app, batch):
    """By hand: product cost per litre of the batch (raw materials; labour,
    electricity and water are monthly operating expenses) x 20 + the 20 L
    bucket's price."""
    c = q1(app, "SELECT (raw_material_cost + machinery_cost + packaging_cost + other_cost) "
                "/ quantity AS cost_per_unit FROM production_costs WHERE batch_id = %s",
           (batch["id"],))
    bucket = q1(app, "SELECT rm.unit_price FROM packaging_run_items pi JOIN raw_materials rm "
                     "ON rm.id = pi.raw_material_id JOIN finished_goods_inventory g "
                     "ON g.id = pi.finished_good_id WHERE g.batch_id = %s AND g.pack_size = '20 L'",
                (batch["id"],))
    return Decimal(c["cost_per_unit"]) * 20 + Decimal(bucket["unit_price"] if bucket else 0)


def deliver(client, dist, maker_user, product, packs):
    order = place(dist, maker_user["id"], [line(product, "20 L", packs)])
    act(client, order, "accept")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return order


def figures(app, maker_user):
    with app.app_context():
        return manufacturer_profit.profit(maker_user["id"],
                                          Period("all", date(2000, 1, 1), date.today()))


def money(v):
    return Decimal(v).quantize(CENT, ROUND_HALF_UP)


def test_profit_of_delivered_sales(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = deliver(client, dist, maker, product, 3)
    place(dist, maker["id"], [line(product, "20 L", 1)])  # pending: not a sale
    unit = unit_cost_20l(app, batch)
    assert unit > 0
    f = figures(app, maker)
    assert f["packs"] == 3
    assert f["sales"] == PRICE_20L * 3
    assert f["cost"] == money(unit * 3)
    assert f["gross_profit"] == PRICE_20L * 3 - money(unit * 3)
    assert f["profit"] == f["gross_profit"] - f["operating"]["total"]
    p = f["products"][0]
    assert (p["pack_size"], p["packs"], p["selling_price"], p["unit_cost"]) == (
        "20 L", 3, PRICE_20L, money(unit))
    assert p["profit_per_pack"] == PRICE_20L - money(unit)
    # Daily, monthly and overall agree.
    assert len(f["days"]) == len(f["months"]) == 1
    assert f["days"][0]["profit"] == f["months"][0]["profit"] == f["gross_profit"]
    assert f["months"][0]["net"] == f["profit"]
    # Payments: the invoice is pending until the manufacturer verifies a payment.
    invoice = q1(app, "SELECT invoice_amount FROM receivables WHERE order_id = %s", (order["id"],))
    assert (f["received"], f["pending"], f["refunds"]) == (0, Decimal(invoice["invoice_amount"]), 0)
    # Page and PDF.
    html = client.get(URL + "?period=all").get_data(as_text=True)
    for text in ("Profit &amp; Loss", "Total Sales Revenue", "Total Expenses",
                 "Pending Dealer Payments", "Received Payments", "Total Refunds",
                 "Product-wise profit", "Monthly profit &amp; loss", "Weekly profit &amp; loss", "Daily gross profit", "14,730.00"):
        assert text in html, text
    pdf = client.get(URL + "/pdf?period=all")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")


def test_returns_reduce_sales_and_damaged_packs_stay_a_cost(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = stocked(client)
    order = deliver(client, dist, maker, product, 3)
    item = items_of(app, order)["20 L"]
    unit = unit_cost_20l(app, batch)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")
    receive_and_inspect(client, number, sellable=1, damaged=1)
    f = figures(app, maker)
    # By hand: 1 pack still sold; both returned packs' sale reversed (no refund paid,
    # so their full price); the sellable one's cost reversed, the damaged one's kept.
    assert f["packs"] == 1
    assert f["sales"] == PRICE_20L * 3 - PRICE_20L * 2
    assert f["cost"] == money(unit * 2)
    assert f["gross_profit"] == PRICE_20L - money(unit * 2)
    assert f["products"][0]["damage_loss"] == money(unit)


def test_cancelled_and_rejected_orders_are_not_counted(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = stocked(client)
    rejected = place(dist, maker["id"], [line(product, "20 L", 1)])
    act(client, rejected, "reject", reason="No stock for you")
    f = figures(app, maker)
    assert (f["packs"], f["sales"], f["cost"], f["gross_profit"]) == (0, 0, 0, 0)
    html = client.get(URL + "?period=all").get_data(as_text=True)
    assert "No paint delivered to dealers in this period." in html


def test_date_filter_and_access(app, client, maker, distributor, dealer):
    dist, _ = distributor
    product, _, _ = stocked(client)
    deliver(client, dist, maker, product, 1)
    with app.app_context():
        old = manufacturer_profit.profit(maker["id"], Period("custom", date(2001, 1, 1),
                                                             date(2001, 12, 31)))
    assert old["packs"] == 0
    assert client.get(URL + "?period=today").status_code == 200
    dealer_client, _ = dealer
    assert dealer_client.get(URL).status_code in (302, 403)
    assert dist.get(URL + "/pdf").status_code in (302, 403)

"""Dealer Inventory page (/distributor/stock-inventory).

The page reads the dealer's own ``distributor_stock`` rows: packs delivered by a
manufacturer appear, a customer order takes them away, and nothing else (the
manufacturer's stock, another dealer's stock) is ever shown. Run with:
    python -m pytest -v tests/test_dealer_inventory.py
"""
from decimal import Decimal

from modules import distributor_stock
from tests.test_phase3 import maker, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import q1
from tests.test_phase6 import (TRANSPORT, act, dealer, delivered_to_distributor,  # noqa: F401
                               distributor, line, place, stocked)

URL = "/distributor/stock-inventory"


def inv(app, distributor_id):
    with app.app_context():
        return distributor_stock.inventory(distributor_id)


def test_stock_status_lines():
    assert distributor_stock.stock_status(0) == "OUT_OF_STOCK"
    assert distributor_stock.stock_status(1) == "LOW_STOCK"
    assert distributor_stock.stock_status(5) == "LOW_STOCK"
    assert distributor_stock.stock_status(6) == "IN_STOCK"


def test_empty_before_any_delivery_and_no_manufacturer_stock(app, client, maker, distributor):
    dist, _ = distributor
    stocked(client)  # the manufacturer has packed stock, the dealer has received nothing
    html = dist.get(URL).get_data(as_text=True)
    assert "No paint yet" in html and "Premium Interior Emulsion" not in html


def test_delivery_adds_stock_and_customer_order_reduces_it(app, client, maker, distributor,
                                                           dealer):
    dist, dist_user = distributor
    dealer_client, dealer_user = dealer
    product, batch, _ = delivered_to_distributor(app, client, dist, maker, quantity=4)
    dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": "20 L", "selling_price": "5400"})

    rows = inv(app, dist_user["id"])
    assert len(rows) == 1
    r = rows[0]
    assert (r["product_code"], r["batch_code"], r["pack_size"]) == (
        product["product_code"], batch["batch_code"], "20 L")
    assert (r["buckets"], r["litres"], r["status"]) == (4, Decimal("80"), "LOW_STOCK")
    assert r["selling_price"] == Decimal("5400.00")
    html = dist.get(URL).get_data(as_text=True)
    for text in ("Premium Interior Emulsion", batch["batch_code"], "20 L", "80", "Low Stock",
                 "5,400.00"):
        assert text in html, text

    # A customer cannot buy more than is free.
    place(dealer_client, dist_user["id"], [line(product, "20 L", 5)], expected=409)
    order = place(dealer_client, dist_user["id"], [line(product, "20 L", 2)])
    act(dist, order, "accept")
    r = inv(app, dist_user["id"])[0]
    assert (r["buckets"], r["quantity_reserved"], r["litres"], r["status"]) == (
        2, 2, Decimal("40"), "LOW_STOCK")
    act(dist, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    r = inv(app, dist_user["id"])[0]
    assert (r["buckets"], r["quantity_reserved"], r["quantity_dispatched"]) == (2, 0, 2)

    totals = distributor_stock.inventory_totals(inv(app, dist_user["id"]))
    assert (totals["products"], totals["buckets"], totals["litres"], totals["low"]) == (
        1, 2, Decimal("40"), 1)
    # Filters.
    assert "No stock matches" in dist.get(URL + "?status=IN_STOCK").get_data(as_text=True)
    assert batch["batch_code"] in dist.get(URL + "?status=LOW_STOCK").get_data(as_text=True)
    assert "No stock matches" in dist.get(URL + "?q=zzz").get_data(as_text=True)


def test_sold_out_batch_shows_out_of_stock(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    dealer_client, _ = dealer
    product, _, _ = delivered_to_distributor(app, client, dist, maker, quantity=2)
    order = place(dealer_client, dist_user["id"], [line(product, "20 L", 2)])
    act(dist, order, "accept")
    r = inv(app, dist_user["id"])[0]
    assert (r["buckets"], r["litres"], r["status_label"]) == (0, Decimal("0"), "Out of Stock")


def test_expired_batch_is_not_counted_as_sellable(app, client, maker, distributor):
    dist, dist_user = distributor
    _, batch, _ = delivered_to_distributor(app, client, dist, maker, quantity=3)
    from database.db import execute
    with app.app_context():
        execute("UPDATE production_batches SET expiry_date = DATE_SUB(CURDATE(), INTERVAL 1 DAY)"
                " WHERE id = %s", (batch["id"],))
    r = inv(app, dist_user["id"])[0]
    assert (r["buckets"], r["held_back"], r["status"], r["can_sell"]) == (
        0, 3, "OUT_OF_STOCK", False)
    assert "not for sale" in dist.get(URL).get_data(as_text=True)


def test_inventory_is_private_to_each_dealer(app, client, maker, distributor, dealer, actions):
    dist, dist_user = distributor
    delivered_to_distributor(app, client, dist, maker, quantity=3)
    other = q1(app, "SELECT COUNT(*) AS n FROM distributor_stock WHERE distributor_id <> %s",
               (dist_user["id"],))["n"]
    assert other == 0
    # Customers and manufacturers cannot open the dealer page.
    dealer_client, _ = dealer
    assert dealer_client.get(URL).status_code in (302, 403)
    assert client.get(URL).status_code in (302, 403)


def test_sidebar_links_to_inventory(distributor):
    dist, _ = distributor
    html = dist.get("/distributor/inventory").get_data(as_text=True)
    assert URL in html

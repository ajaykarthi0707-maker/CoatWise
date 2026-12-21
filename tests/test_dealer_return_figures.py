"""Dealer return figures per product and pack size, across several orders:

    can return = purchased - previously returned - sold - pending
    purchased  = sold + returned + current stock + pending

The dealer's return form shows one row per product and pack size (not one per
order line, which used to cap "can return" at that order's quantity). Run with:
    python -m pytest -v tests/test_dealer_return_figures.py
"""
import pytest

from modules import returns
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase6 import (TRANSPORT, act, dealer, distributor, line, place,  # noqa: F401
                               stocked)
from tests.test_refunds import receive_and_inspect
from tests.test_returns_multi import customer_buys, items_of, lines, request, set_price

SIZE = "4 L"


def deliver(client, dist, maker_user, product, packs):
    order = place(dist, maker_user["id"], [line(product, SIZE, packs)])
    act(client, order, "accept")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return order


def figures(app, dist_user, product):
    with app.app_context():
        return returns.dealer_return_stock(dist_user["id"], product["id"], SIZE)


@pytest.mark.parametrize("purchased,returned,sold,pending,expected", [
    (6, 0, 1, 0, 5), (10, 4, 4, 0, 2), (20, 5, 10, 2, 3), (15, 3, 7, 0, 5), (10, 2, 8, 0, 0)])
def test_can_return(app, client, maker, distributor, dealer, purchased, returned, sold, pending,
                    expected):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, _ = stocked(client, [{"pack_size": SIZE, "packs": 20}])
    # Bought on two orders, as in the reported case (4 + 2 = 6).
    first = deliver(client, dist, maker, product, purchased - purchased // 3)
    deliver(client, dist, maker, product, purchased // 3)
    set_price(dist, product, SIZE, "1200")
    item = items_of(app, first)[SIZE]
    if returned:
        done = request(dist, [(item, returned, "RETURN", "Earlier return")])
        client.post(f"/returns/{done}/approve")
        receive_and_inspect(client, done, sellable=returned)
    if sold:
        customer_buys(app, dist, customer, dist_user, product, [(SIZE, sold)])
    if pending:
        request(dist, [(item, pending, "RETURN", "Waiting")])
    f = figures(app, dist_user, product)
    assert (f["purchased"], f["returned"], f["sold"], f["pending"], f["can_return"]) == (
        purchased, returned, sold, pending, expected)
    assert f["purchased"] == f["sold"] + f["returned"] + f["in_stock"] + f["pending"]
    assert not f["inconsistent"]
    # The form: one row for the product, showing the product's figure.
    with app.app_context():
        rows = [r for r in returns.returnable_items(dist_user["id"]) if r["product_id"] == product["id"]]
    if expected:
        assert len(rows) == 1 and rows[0]["open"] == expected
        html = request(dist, [(item, expected + 1, "RETURN", "Too many")], expected=400)
        assert "You can return only" in html or "can still be returned" in html
        number = request(dist, [(item, expected, "RETURN", "All that is left")])
        assert sum(r["quantity"] for r in lines(app, number)) == expected
        assert figures(app, dist_user, product)["can_return"] == 0
    else:
        assert rows == []
        request(dist, [(item, 1, "RETURN", "Nothing left")], expected=400)


def test_request_is_split_over_the_orders_oldest_first(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, _ = stocked(client, [{"pack_size": SIZE, "packs": 20}])
    first = deliver(client, dist, maker, product, 4)
    second = deliver(client, dist, maker, product, 2)
    # Choosing the same product twice (by its two order lines) is refused.
    html = request(dist, [(items_of(app, second)[SIZE], 1, "RETURN", "a"),
                          (items_of(app, first)[SIZE], 1, "RETURN", "b")], expected=400)
    assert "chosen twice" in html
    number = request(dist, [(items_of(app, first)[SIZE], 5, "RETURN", "Surplus")])
    got = [(r["order_id"], r["quantity"]) for r in lines(app, number)]
    assert got == [(first["id"], 4), (second["id"], 1)]

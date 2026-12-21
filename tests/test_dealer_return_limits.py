"""Dealer -> manufacturer returns are limited to the packs the dealer still holds.

    can return = received - sold to customers - already returned or requested

per product and pack size, checked on the server. Customer -> dealer returns keep
their own rule (packs bought minus packs already returned). Run with:
    python -m pytest -v tests/test_dealer_return_limits.py
"""
from modules import returns
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import dealer, distributor  # noqa: F401  (fixtures)
from tests.test_refunds import receive_and_inspect
from tests.test_returns_multi import (customer_buys, dealer_buys, items_of, lines, request,
                                      set_price)

MESSAGE = "Return quantity exceeds available inventory. You can return only"


def four_received(app, client, maker_user, dist, dist_user, customer, sold):
    """The dealer receives 4 x 20 L and sells ``sold`` of them to a customer."""
    product, batch, purchase = dealer_buys(client, dist, maker_user, [("20 L", 4)],
                                           [{"pack_size": "20 L", "packs": 4}])
    set_price(dist, product, "20 L", "5400")
    sale = customer_buys(app, dist, customer, dist_user, product, [("20 L", sold)]) if sold else None
    return product, items_of(app, purchase)["20 L"], sale


def stock(app, dist_user, product):
    with app.app_context():
        return returns.dealer_return_stock(dist_user["id"], product["id"], "20 L")


def count(app, dist_user):
    return q1(app, "SELECT COUNT(*) AS n FROM return_requests WHERE requester_id = %s",
              (dist_user["id"],))["n"]


def test_received_4_sold_3_return_1_allowed(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=3)
    figures = stock(app, dist_user, product)
    assert (figures["received"], figures["sold"], figures["in_stock"], figures["can_return"]) == (
        4, 3, 1, 1)
    # The form shows what can be returned.
    html = dist.get("/returns/new").get_data(as_text=True)
    assert "Total purchased" in html and "Pending returns" in html and 'max="1"' in html
    number = request(dist, [(item, 1, "RETURN", "Surplus")])
    assert lines(app, number)[0]["quantity"] == 1


def test_received_4_sold_3_return_2_rejected(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    _, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=3)
    html = request(dist, [(item, 2, "RETURN", "Surplus")], expected=400)
    assert f"{MESSAGE} 1 bucket " in html
    assert count(app, dist_user) == 0


def test_received_4_sold_4_return_1_rejected(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=4)
    assert stock(app, dist_user, product)["can_return"] == 0
    html = request(dist, [(item, 1, "RETURN", "Surplus")], expected=400)
    assert f"{MESSAGE} 0 buckets" in html
    assert count(app, dist_user) == 0
    # Nothing left to offer on the form either.
    assert "Return Premium Interior Emulsion 20 L" not in dist.get("/returns/new").get_data(
        as_text=True)


def test_received_4_sold_0_return_4_allowed(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    _, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=0)
    number = request(dist, [(item, 4, "RETURN", "Wrong shade ordered")])
    assert lines(app, number)[0]["quantity"] == 4


def test_already_returned_1_then_another_1_rejected(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=3)
    number = request(dist, [(item, 1, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")
    receive_and_inspect(client, number, sellable=1)  # received: it left the dealer's stock
    figures = stock(app, dist_user, product)
    assert (figures["in_stock"], figures["returned"], figures["sold"], figures["can_return"]) == (
        0, 1, 3, 0)
    request(dist, [(item, 1, "RETURN", "Again")], expected=400)
    assert count(app, dist_user) == 1


def test_pending_return_1_then_another_1_rejected(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=3)
    request(dist, [(item, 1, "RETURN", "Surplus")])
    figures = stock(app, dist_user, product)
    assert (figures["pending"], figures["can_return"]) == (1, 0)
    html = request(dist, [(item, 1, "RETURN", "Again")], expected=400)
    assert MESSAGE in html
    assert count(app, dist_user) == 1


def test_rejected_return_frees_the_packs_again(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=3)
    number = request(dist, [(item, 1, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/reject", data={"response": "Not accepted"})
    assert lines(app, number)[0]["status"] == "REJECTED"
    assert stock(app, dist_user, product)["can_return"] == 1
    request(dist, [(item, 1, "RETURN", "Surplus, second try")])


def test_receipt_deducts_the_dealers_stock_once(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, _ = four_received(app, client, maker, dist, dist_user, customer, sold=1)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    client.post(f"/returns/{number}/receive")  # a second click changes nothing
    figures = stock(app, dist_user, product)
    assert (figures["in_stock"], figures["returned"], figures["pending"],
            figures["can_return"]) == (1, 2, 0, 1)


def test_customer_returns_held_aside_can_be_sent_back(app, client, maker, distributor, dealer):
    """A pack a customer brought back damaged is in the dealer's hands again."""
    dist, dist_user = distributor
    customer, _ = dealer
    product, item, sale = four_received(app, client, maker, dist, dist_user, customer, sold=4)
    back = request(customer, [(items_of(app, sale)["20 L"], 1, "DAMAGE", "Dented")])
    dist.post(f"/returns/{back}/approve")
    receive_and_inspect(dist, back, damaged=1)
    figures = stock(app, dist_user, product)
    assert (figures["sold"], figures["in_stock"], figures["can_return"]) == (3, 1, 1)
    request(dist, [(item, 1, "DAMAGE", "Dented, customer return")])


def test_customer_return_rules_are_unchanged(app, client, maker, distributor, dealer):
    """The customer's own limit is what they bought, whatever the dealer holds."""
    dist, dist_user = distributor
    customer, _ = dealer
    _, _, sale = four_received(app, client, maker, dist, dist_user, customer, sold=4)
    item = items_of(app, sale)["20 L"]
    request(customer, [(item, 5, "RETURN", "Too many")], expected=400)
    number = request(customer, [(item, 4, "RETURN", "Changed my mind")])
    assert lines(app, number)[0]["quantity"] == 4


# --- Purchased 10, previously returned 2, sold 6 -> can return 2 ---------------------------
def ten_with_two_returned_and_six_sold(app, client, maker_user, dist, dist_user, customer):
    product, _, purchase = dealer_buys(client, dist, maker_user, [("20 L", 10)],
                                       [{"pack_size": "20 L", "packs": 10}])
    set_price(dist, product, "20 L", "5400")
    item = items_of(app, purchase)["20 L"]
    first = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{first}/approve")
    receive_and_inspect(client, first, sellable=2)
    customer_buys(app, dist, customer, dist_user, product, [("20 L", 3)])  # two sales
    customer_buys(app, dist, customer, dist_user, product, [("20 L", 3)])
    return product, item


def test_purchased_10_returned_2_sold_6_can_return_2(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item = ten_with_two_returned_and_six_sold(app, client, maker, dist, dist_user,
                                                       customer)
    f = stock(app, dist_user, product)
    assert (f["purchased"], f["returned"], f["sold"], f["in_stock"], f["pending"],
            f["can_return"], f["inconsistent"]) == (10, 2, 6, 2, 0, 2, False)
    html = dist.get("/returns/new").get_data(as_text=True)
    for heading in ("Total purchased", "Prev. returned", "Total sold", "Current stock",
                    "Pending returns", "Can return"):
        assert heading in html, heading
    assert 'max="2"' in html
    html = request(dist, [(item, 3, "RETURN", "Too many")], expected=400)
    assert f"{MESSAGE} 2 buckets" in html
    number = request(dist, [(item, 2, "RETURN", "The rest")])
    f = stock(app, dist_user, product)
    assert (f["in_stock"], f["pending"], f["can_return"]) == (0, 2, 0)
    # The manufacturer sees the same figures on the request.
    page = client.get(f"/returns/{number}").get_data(as_text=True)
    assert "10 purchased &middot; 2 returned &middot; 6 sold &middot; 0 in stock &middot; 2 in pending returns" in page
    # And Dealer Inventory: 2 on hand, both reserved for the return, none for sale.
    with app.app_context():
        from modules import distributor_stock
        row = distributor_stock.inventory(dist_user["id"])[0]
    assert (row["total"], row["return_held"], row["buckets"]) == (2, 2, 0)


def test_rejected_and_cancelled_returns_release_and_approved_keep_holding(app, client, maker,
                                                                         distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item = ten_with_two_returned_and_six_sold(app, client, maker, dist, dist_user,
                                                       customer)
    one = request(dist, [(item, 1, "RETURN", "One")])
    two = request(dist, [(item, 1, "RETURN", "Two")])  # multiple requests
    assert stock(app, dist_user, product)["can_return"] == 0
    client.post(f"/returns/{one}/reject", data={"response": "No"})
    assert stock(app, dist_user, product)["can_return"] == 1
    client.post(f"/returns/{two}/approve")  # approved: still held
    f = stock(app, dist_user, product)
    assert (f["pending"], f["can_return"]) == (1, 1)
    dist.post(f"/returns/{two}/cancel")
    f = stock(app, dist_user, product)
    assert (f["pending"], f["in_stock"], f["can_return"], f["inconsistent"]) == (0, 2, 2, False)


def test_inconsistent_records_show_zero_or_less_and_are_flagged(app, client, maker, distributor,
                                                                dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, item = ten_with_two_returned_and_six_sold(app, client, maker, dist, dist_user,
                                                       customer)
    from database.db import execute
    with app.app_context():  # stock wiped outside the app: records no longer add up
        execute("UPDATE distributor_stock SET quantity_available = 0, quantity_received = "
                "quantity_received - 2 WHERE distributor_id = %s", (dist_user["id"],))
    f = stock(app, dist_user, product)
    assert (f["can_return"], f["inconsistent"]) == (0, True)  # never negative, flagged
    html = dist.get("/returns/new").get_data(as_text=True)
    assert "Check stock" in html and "disabled" in html
    request(dist, [(item, 1, "RETURN", "Try")], expected=400)

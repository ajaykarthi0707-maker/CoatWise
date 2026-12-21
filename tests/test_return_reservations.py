"""Dealer -> manufacturer returns hold their buckets from the request on.

    available for sale = on hand - reserved for customer orders - held for returns

A rejection or cancellation puts exactly the held buckets back; the receipt ends
the hold without deducting anything again. Run with:
    python -m pytest -v tests/test_return_reservations.py
"""
from modules import distributor_stock
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1, qall
from tests.test_phase6 import TRANSPORT, act, dealer, distributor, line, place  # noqa: F401
from tests.test_refunds import receive_and_inspect
from tests.test_returns_multi import (customer_buys, dealer_buys, free, items_of, lines,
                                      request, set_price, two_line_dealer_order)
from tests.test_stage5_6 import flashes

INV = "/distributor/stock-inventory"


def four(app, client, maker_user, dist):
    product, batch, purchase = dealer_buys(client, dist, maker_user, [("20 L", 4)],
                                           [{"pack_size": "20 L", "packs": 4}])
    set_price(dist, product, "20 L", "5400")
    return product, batch, items_of(app, purchase)["20 L"]


def figures(app, dist_user):
    with app.app_context():
        r = distributor_stock.inventory(dist_user["id"])[0]
    return r["total"], r["return_held"], r["buckets"]


def stock_row(app, dist_user):
    return q1(app, "SELECT * FROM distributor_stock WHERE distributor_id = %s",
              (dist_user["id"],))


def test_1_2_request_holds_2_of_4_and_customer_cannot_buy_3(app, client, maker, distributor,
                                                            dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, item = four(app, client, maker, dist)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    assert figures(app, dist_user) == (4, 2, 2)
    html = dist.get(INV).get_data(as_text=True)
    assert "Reserved for return" in html
    # The customer catalogue offers 2; an order for 3 is refused with the reason.
    offered = customer.get("/api/orders/catalogue").get_json()["data"]
    assert [i["free"] for i in offered] == [2]
    response = customer.post("/api/orders", json={"supplier_id": dist_user["id"],
                                                  "items": [line(product, "20 L", 3)]})
    assert response.status_code == 409
    message = response.get_json()["error"]["message"]
    assert ("Only 2 buckets are available for sale. The remaining 2 buckets are reserved for "
            "a manufacturer return.") in message
    # Two buckets can still be sold.
    customer_buys(app, dist, customer, dist_user, product, [("20 L", 2)])
    assert figures(app, dist_user) == (2, 2, 0)
    assert lines(app, number)[0]["status"] == "PENDING"


def test_3_rejection_releases_all_4(app, client, maker, distributor):
    dist, dist_user = distributor
    _, _, item = four(app, client, maker, dist)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/reject", data={"response": "Not accepted"})
    assert lines(app, number)[0]["status"] == "REJECTED"
    assert figures(app, dist_user) == (4, 0, 4)
    row = stock_row(app, dist_user)
    assert (row["quantity_received"], row["quantity_available"]) == (4, 4)  # nothing created
    client.post(f"/returns/{number}/reject", data={"response": "Again"})  # no double release
    assert figures(app, dist_user) == (4, 0, 4)


def test_4_dealer_cancels_before_receipt(app, client, maker, distributor):
    dist, dist_user = distributor
    _, _, item = four(app, client, maker, dist)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")  # approved still holds the buckets
    assert figures(app, dist_user) == (4, 2, 2)
    page = dist.get(f"/returns/{number}").get_data(as_text=True)
    assert "Cancel request" in page
    dist.post(f"/returns/{number}/cancel", data={"response": "Sold them after all"})
    assert lines(app, number)[0]["status"] == "CANCELLED", flashes(dist)
    assert figures(app, dist_user) == (4, 0, 4)
    events = [e["status"] for e in qall(
        app, "SELECT e.status FROM return_request_events e JOIN return_requests r "
             "ON r.id = e.request_id WHERE r.request_number = %s ORDER BY e.id", (number,))]
    assert events == ["PENDING", "APPROVED", "CANCELLED"]
    dist.post(f"/returns/{number}/cancel")  # once only
    assert figures(app, dist_user) == (4, 0, 4)
    # The manufacturer cannot act on a cancelled request.
    client.post(f"/returns/{number}/receive")
    assert lines(app, number)[0]["status"] == "CANCELLED"


def test_5_6_receipt_deducts_once_and_blocks_cancelling(app, client, maker, distributor):
    dist, dist_user = distributor
    _, _, item = four(app, client, maker, dist)
    number = request(dist, [(item, 2, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    client.post(f"/returns/{number}/receive")  # a second click
    assert lines(app, number)[0]["status"] == "RECEIVED"
    assert figures(app, dist_user) == (2, 0, 2)
    row = stock_row(app, dist_user)
    assert (row["quantity_received"], row["quantity_available"]) == (2, 2)
    dist.post(f"/returns/{number}/cancel")
    assert lines(app, number)[0]["status"] == "RECEIVED"
    assert "can no longer be cancelled" in flashes(dist)
    assert figures(app, dist_user) == (2, 0, 2)
    receive_and_inspect(client, number, receive=False, sellable=2)
    assert figures(app, dist_user) == (2, 0, 2)  # inspection changes only the maker's stock


def test_7_two_requests_cannot_hold_the_same_buckets(app, client, maker, distributor):
    dist, dist_user = distributor
    _, _, item = four(app, client, maker, dist)
    request(dist, [(item, 3, "RETURN", "Surplus")])
    html = request(dist, [(item, 2, "RETURN", "Surplus again")], expected=400)
    assert "Only 1 pack(s)" in html or "You can return only 1 bucket" in html
    request(dist, [(item, 1, "RETURN", "The last one")])
    assert figures(app, dist_user) == (4, 4, 0)


def test_8_multi_product_request_holds_each_product(app, client, maker, distributor):
    dist, dist_user = distributor
    product, _, order = two_line_dealer_order(client, dist, maker)
    ids = items_of(app, order)
    before = {r["pack_size"]: r["quantity_available"] for r in qall(
        app, "SELECT pack_size, quantity_available FROM distributor_stock "
             "WHERE distributor_id = %s", (dist_user["id"],))}
    number = request(dist, [(ids["20 L"], 1, "RETURN", "Surplus"),
                            (ids["4 L"], 2, "DAMAGE", "Dented")])
    after = {r["pack_size"]: r["quantity_available"] for r in qall(
        app, "SELECT pack_size, quantity_available FROM distributor_stock "
             "WHERE distributor_id = %s", (dist_user["id"],))}
    assert (before["20 L"] - after["20 L"], before["4 L"] - after["4 L"]) == (1, 2)
    with app.app_context():
        held = {s: distributor_stock.return_held(dist_user["id"], product["id"], s)
                for s in ("20 L", "4 L")}
    assert held == {"20 L": 1, "4 L": 2}
    client.post(f"/returns/{number}/reject", data={"response": "No"})
    restored = {r["pack_size"]: r["quantity_available"] for r in qall(
        app, "SELECT pack_size, quantity_available FROM distributor_stock "
             "WHERE distributor_id = %s", (dist_user["id"],))}
    assert restored == before


def test_9_customer_damaged_return_still_works(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, item = four(app, client, maker, dist)
    sale = customer_buys(app, dist, customer, dist_user, product, [("20 L", 2)])
    back = request(customer, [(items_of(app, sale)["20 L"], 1, "DAMAGE", "Dented")])
    dist.post(f"/returns/{back}/approve")
    receive_and_inspect(dist, back, damaged=1)
    assert lines(app, back)[0]["status"] == "INSPECTED"
    assert free(app, dist_user["id"]) == 2  # damaged: not back on sale
    # The dealer can send the damaged one plus the 2 free ones back; it is held at once.
    number = request(dist, [(item, 3, "DAMAGE", "Dented plus surplus")])
    row = lines(app, number)[0]
    assert (row["held_taken"], row["stock_taken"]) == (1, 2)
    assert free(app, dist_user["id"]) == 0
    dist.post(f"/returns/{number}/cancel")
    assert free(app, dist_user["id"]) == 2  # only the free ones go back on sale
    request(dist, [(item, 1, "DAMAGE", "Dented")])  # the held-aside one is available again


def test_10_held_buckets_cannot_be_sold_or_dispatched(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, item = four(app, client, maker, dist)
    # A customer order placed before the return request cannot be accepted beyond what is free.
    early = place(customer, dist_user["id"], [line(product, "20 L", 3)])
    request(dist, [(item, 2, "RETURN", "Surplus")])
    response = act(dist, early, "accept", expected=409)
    assert "reserved for a manufacturer return" in response["error"]["message"]
    row = stock_row(app, dist_user)
    assert (row["quantity_available"], row["quantity_reserved"]) == (2, 0)
    # Dispatch without acceptance is refused as before; nothing leaves the held buckets.
    response = dist.post(f"/api/orders/{early['order_number']}/dispatch",
                         json={"status": "DISPATCHED", **TRANSPORT})
    assert response.status_code >= 400
    assert figures(app, dist_user) == (4, 2, 2)

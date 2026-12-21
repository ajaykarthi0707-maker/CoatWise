"""Receiving returns that the buyer no longer holds as free stock, and return
requests with several products.

Part 1 - receipt: a return is checked against the original order line (bought
minus already returned), never against the buyer's current free stock. Packs go
back into free stock only through the inspection (SELLABLE), once.
Part 2 - one request, several products: each with its own quantity, type and
reason, inspected and refunded on its own.
Run with:
    python -m pytest -v tests/test_returns_multi.py
"""
import re
from decimal import Decimal

from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1, qall
from tests.test_phase6 import (  # noqa: F401  (distributor and dealer are fixtures)
    TRANSPORT,
    act,
    dealer,
    distributor,
    line,
    place,
    stocked,
)
from tests.test_refunds import receive_and_inspect
from tests.test_stage5_6 import flashes, order_status, page


# --- Helpers ----------------------------------------------------------------------------------
def dealer_buys(client, dist, maker_user, items, packaging):
    """The dealer buys ``items`` [(size, packs)] from a fresh batch and receives them."""
    product, _, batch = stocked(client, packaging)
    order = place(dist, maker_user["id"], [line(product, size, n) for size, n in items])
    act(client, order, "accept")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return product, batch, order


def set_price(dist, product, size, price):
    response = dist.put("/api/distributor/stock/price", json={
        "product_id": product["id"], "pack_size": size, "selling_price": str(price)})
    assert response.status_code == 200, response.get_json()


def customer_buys(app, dist, customer, dist_user, product, items):
    order = place(customer, dist_user["id"], [line(product, size, n) for size, n in items])
    url = f"/orders/{order['order_number']}"
    dist.post(f"{url}/accept")
    dist.post(f"{url}/process")
    dist.post(f"{url}/dispatch", data={"status": "DISPATCHED", **TRANSPORT})
    customer.post(f"{url}/confirm-delivery")
    assert order_status(app, order) == "DELIVERED"
    return order


def items_of(app, order):
    return {r["pack_size"]: r["id"] for r in qall(
        app, "SELECT id, pack_size FROM order_items WHERE order_id = %s", (order["id"],))}


def request(buyer, picks, reason="", expected=302):
    """picks: [(item_id, packs, type, reason)] on the multi-product form."""
    data = {"items": [str(p[0]) for p in picks], "reason": reason}
    for item_id, packs, kind, why in picks:
        data[f"quantity_{item_id}"] = str(packs)
        data[f"type_{item_id}"] = kind
        data[f"reason_{item_id}"] = why
    response = buyer.post("/returns/new", data=data)
    assert response.status_code == expected, response.get_data(as_text=True)[-800:]
    if expected == 302:
        return re.search(r"/returns/(RET-\d+)", response.headers["Location"])[1]
    return response.get_data(as_text=True)


def lines(app, number):
    return qall(app, "SELECT * FROM return_requests WHERE COALESCE(group_number, request_number)"
                     " = %s ORDER BY id", (number,))


def free(app, dist_id, size=None):
    sql = ("SELECT COALESCE(SUM(quantity_available), 0) AS n FROM distributor_stock "
           "WHERE distributor_id = %s")
    params = [dist_id]
    if size:
        sql += " AND pack_size = %s"
        params.append(size)
    return int(q1(app, sql, params)["n"])


def maker_free(app, batch, size="20 L"):
    return int(q1(app, "SELECT quantity_available AS n FROM finished_goods_inventory "
                       "WHERE batch_id = %s AND pack_size = %s", (batch["id"], size))["n"])


def ten_buckets(app, client, maker_user, dist, dist_user):
    product, batch, _ = dealer_buys(client, dist, maker_user, [("20 L", 10)],
                                    [{"pack_size": "20 L", "packs": 10}])
    set_price(dist, product, "20 L", "5400")
    return product, batch


# =========================================================================================
# Part 1: receiving returns
# =========================================================================================
def test_1_dealer_sold_all_10_and_customer_returns_4(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = ten_buckets(app, client, maker, dist, dist_user)
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 10)])
    assert free(app, dist_user["id"]) == 0                       # all 10 sold
    number = request(customer, [(items_of(app, order)["20 L"], 4, "RETURN", "Wrong shade")])
    dist.post(f"/returns/{number}/approve")
    dist.post(f"/returns/{number}/receive")
    row = lines(app, number)[0]
    assert row["status"] == "RECEIVED" and row["received_at"] is not None
    assert free(app, dist_user["id"]) == 0                       # not yet in free stock
    receive_and_inspect(dist, number, receive=False, sellable=4)
    assert free(app, dist_user["id"]) == 4


def test_2_dealer_sold_8_of_10_and_customer_returns_2(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = ten_buckets(app, client, maker, dist, dist_user)
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 8)])
    assert free(app, dist_user["id"]) == 2
    number = request(customer, [(items_of(app, order)["20 L"], 2, "RETURN", "Too many")])
    dist.post(f"/returns/{number}/approve")
    dist.post(f"/returns/{number}/receive")
    assert free(app, dist_user["id"]) == 2                       # not taken again
    receive_and_inspect(dist, number, receive=False, sellable=2)
    assert free(app, dist_user["id"]) == 4


def test_3_4_5_one_bucket_and_quantity_limits(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = ten_buckets(app, client, maker, dist, dist_user)
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 4)])
    item = items_of(app, order)["20 L"]
    one = request(customer, [(item, 1, "RETURN", "Leftover")])           # 3. one bucket
    assert lines(app, one)[0]["quantity"] == 1
    html = request(customer, [(item, 5, "RETURN", "x")], expected=400)   # 4. more than bought
    assert "Only 3 pack(s)" in html and "4 bought, 1 already returned or requested" in html
    request(customer, [(item, 3, "RETURN", "The rest")])                 # the remaining 3
    request(customer, [(item, 1, "RETURN", "Again")], expected=400)      # 5. claimed twice
    assert q1(app, "SELECT SUM(quantity) AS n FROM return_requests")["n"] == 4


def test_6_7_8_inspection_puts_only_sellable_buckets_back(app, client, maker, distributor,
                                                          dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = ten_buckets(app, client, maker, dist, dist_user)
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 10)])
    number = request(customer, [(items_of(app, order)["20 L"], 5, "RETURN", "Mixed")])
    dist.post(f"/returns/{number}/approve")
    dist.post(f"/returns/{number}/receive")
    dist.post(f"/returns/{number}/receive")                              # twice: refused
    assert "only once" in flashes(dist)
    # Opened buckets can never be sellable.
    receive_and_inspect(dist, number, receive=False, sellable=5, opened=1)
    assert "Opened buckets cannot go back" in flashes(dist)
    receive_and_inspect(dist, number, receive=False, sellable=2, quarantined=1, damaged=1,
                        expired=1, opened=1)
    assert free(app, dist_user["id"]) == 2
    row = lines(app, number)[0]
    assert (row["qty_sellable"], row["qty_quarantined"], row["qty_damaged"], row["qty_expired"],
            row["opened_packs"]) == (2, 1, 1, 1, 1)
    receive_and_inspect(dist, number, receive=False, sellable=5)        # inspect twice: refused
    assert free(app, dist_user["id"]) == 2
    moves = [m["quantity_change"] for m in qall(
        app, "SELECT quantity_change FROM distributor_stock_movements WHERE movement_type = "
             "'RETURN' ORDER BY id")]
    assert moves == [2, 0]                                    # +2 sellable, 3 held (no change)


def test_9_dealer_return_holds_the_packs_until_received(app, client, maker, distributor,
                                                         dealer):
    """A dealer's return request holds its packs out of free stock at once: they
    cannot be sold meanwhile, and the receipt does not deduct them again."""
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch, purchase = dealer_buys(client, dist, maker, [("20 L", 3)],
                                           [{"pack_size": "20 L", "packs": 4}])
    set_price(dist, product, "20 L", "5400")
    before = maker_free(app, batch)
    number = request(dist, [(items_of(app, purchase)["20 L"], 2, "RETURN", "Over-ordered")])
    assert free(app, dist_user["id"]) == 1
    customer_buys(app, dist, customer, dist_user, product, [("20 L", 1)])
    assert free(app, dist_user["id"]) == 0
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    row = lines(app, number)[0]
    assert row["status"] == "RECEIVED", flashes(client)
    assert (row["stock_taken"], row["held_taken"]) == (2, 0)
    assert free(app, dist_user["id"]) == 0
    receive_and_inspect(client, number, receive=False, sellable=1, damaged=1)
    assert maker_free(app, batch) == before + 1


def test_dealer_return_takes_free_packs_once_and_held_packs_first(app, client, maker,
                                                                   distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, batch, purchase = dealer_buys(client, dist, maker, [("20 L", 4)],
                                           [{"pack_size": "20 L", "packs": 4}])
    set_price(dist, product, "20 L", "5400")
    sale = customer_buys(app, dist, customer, dist_user, product, [("20 L", 2)])
    assert free(app, dist_user["id"]) == 2
    # The customer brings one back damaged: the dealer holds it aside (not for sale).
    back = request(customer, [(items_of(app, sale)["20 L"], 1, "DAMAGE", "Dented")])
    dist.post(f"/returns/{back}/approve")
    receive_and_inspect(dist, back, damaged=1)
    assert free(app, dist_user["id"]) == 2
    # The dealer sends 2 packs back: the held one first, then one free pack.
    item = items_of(app, purchase)["20 L"]
    number = request(dist, [(item, 2, "DAMAGE", "Dented and surplus")])
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    row = lines(app, number)[0]
    assert (row["held_taken"], row["stock_taken"]) == (1, 1)
    assert free(app, dist_user["id"]) == 1
    client.post(f"/returns/{number}/receive")                           # once only
    assert free(app, dist_user["id"]) == 1


def test_10_refund_and_profit_stay_correct(app, client, maker, distributor, dealer):
    from modules import distributor_stock

    dist, dist_user = distributor
    customer, _ = dealer
    product, _ = ten_buckets(app, client, maker, dist, dist_user)
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 10)])
    with app.app_context():
        before = distributor_stock.profit(dist_user["id"])
    number = request(customer, [(items_of(app, order)["20 L"], 4, "RETURN", "Surplus")])
    dist.post(f"/returns/{number}/approve")
    receive_and_inspect(dist, number, sellable=3, damaged=1)
    with app.app_context():
        after = distributor_stock.profit(dist_user["id"])
        unit_cost = before["cost"] / 10
    # The order was not paid: nothing to refund; 4 sales reversed at the original price,
    # the cost of the 3 packs back on sale reversed, the damaged one stays a loss.
    assert after["sales"] == before["sales"] - Decimal("21600.00")
    assert after["cost"] == (before["cost"] - unit_cost * 3).quantize(Decimal("0.01"))
    response = dist.post(f"/returns/{number}/refund", data={"amount": "100"})
    assert response.status_code == 302 and "Nothing is left to refund" in flashes(dist)


# =========================================================================================
# Part 2: several products in one request
# =========================================================================================
def two_line_dealer_order(client, dist, maker_user):
    return dealer_buys(client, dist, maker_user, [("20 L", 3), ("4 L", 4)], None)


def test_one_product_through_the_multi_form(app, client, maker, distributor):
    dist, _ = distributor
    _, _, order = two_line_dealer_order(client, dist, maker)
    number = request(dist, [(items_of(app, order)["4 L"], 2, "RETURN", "Surplus")])
    assert [(r["quantity"], r["group_number"]) for r in lines(app, number)] == [(2, number)]


def test_two_products_with_their_own_quantities_and_reasons(app, client, maker, distributor):
    dist, _ = distributor
    _, _, order = two_line_dealer_order(client, dist, maker)
    ids = items_of(app, order)
    number = request(dist, [(ids["20 L"], 2, "RETURN", "Over-ordered"),
                            (ids["4 L"], 3, "DAMAGE", "")], reason="Lids dented")
    rows = lines(app, number)
    assert [(r["order_item_id"], r["quantity"], r["request_type"], r["reason"], r["order_id"])
            for r in rows] == [(ids["20 L"], 2, "RETURN", "Over-ordered", order["id"]),
                               (ids["4 L"], 3, "DAMAGE", "Lids dented", order["id"])]
    assert rows[0]["request_number"] == number and rows[1]["group_number"] == number
    # One request on the lists and one notification to the seller.
    html = page(client, "/returns")
    assert html.count(f'>{number}<') == 1 and rows[1]["request_number"] not in html
    assert q1(app, "SELECT COUNT(*) AS n FROM notifications WHERE kind = 'RETURN_REQUEST'")["n"] == 1
    detail = page(dist, f"/returns/{rows[1]['request_number']}")     # any line opens the request
    for text in (number, order["order_number"], "Over-ordered", "Lids dented", "Return qty"):
        assert text in detail, text


def test_invalid_selections_create_nothing(app, client, maker, distributor):
    dist, _ = distributor
    _, _, order = two_line_dealer_order(client, dist, maker)
    ids = items_of(app, order)
    html = request(dist, [], reason="x", expected=400)
    assert "Select at least one product" in html
    html = request(dist, [(ids["20 L"], 1, "RETURN", "ok"), (ids["4 L"], 5, "RETURN", "too many")],
                   expected=400)
    assert "Only 4 pack(s)" in html
    request(dist, [(ids["20 L"], 1, "RETURN", "")], expected=400)          # no reason at all
    assert q1(app, "SELECT COUNT(*) AS n FROM return_requests")["n"] == 0


def test_partial_return_then_the_rest_later(app, client, maker, distributor):
    dist, _ = distributor
    _, _, order = two_line_dealer_order(client, dist, maker)
    ids = items_of(app, order)
    request(dist, [(ids["20 L"], 1, "RETURN", "First"), (ids["4 L"], 1, "RETURN", "First")])
    request(dist, [(ids["20 L"], 2, "RETURN", "Rest"), (ids["4 L"], 3, "RETURN", "Rest")])
    request(dist, [(ids["20 L"], 1, "RETURN", "More")], expected=400)
    assert "You have no delivered orders" in page(dist, "/returns/new")


def test_each_product_is_inspected_on_its_own(app, client, maker, distributor):
    dist, dist_user = distributor
    _, batch, order = two_line_dealer_order(client, dist, maker)
    ids = items_of(app, order)
    before = {s: maker_free(app, batch, s) for s in ("20 L", "4 L")}
    number = request(dist, [(ids["20 L"], 2, "RETURN", "Surplus"),
                            (ids["4 L"], 3, "DAMAGE", "Leaking")])
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    first, second = lines(app, number)
    assert (first["status"], second["status"]) == ("RECEIVED", "RECEIVED")
    assert (free(app, dist_user["id"], "20 L"), free(app, dist_user["id"], "4 L")) == (1, 1)
    # Counts must add up for each product.
    receive_and_inspect(client, second["request_number"], receive=False, damaged=2)
    assert "Classify all 3 returned pack(s)" in flashes(client)
    receive_and_inspect(client, first["request_number"], receive=False, sellable=2)
    receive_and_inspect(client, second["request_number"], receive=False, sellable=1, damaged=2)
    assert maker_free(app, batch, "20 L") == before["20 L"] + 2
    assert maker_free(app, batch, "4 L") == before["4 L"] + 1
    html = page(client, f"/returns/{number}")
    assert "Inspected" in html and html.count("Inspection result") >= 2


def test_refunds_for_several_returned_products(app, client, maker, distributor):
    from tests.test_receivables import payments_of, submit, verify

    dist, _ = distributor
    _, _, order = two_line_dealer_order(client, dist, maker)   # 3 x 4,910 + 4 x 982 = 18,658
    submit(dist, order, "18658", "UTR-FULL")
    verify(client, payments_of(app, order)[0]["receipt_number"])
    ids = items_of(app, order)
    number = request(dist, [(ids["20 L"], 2, "RETURN", "Surplus"),
                            (ids["4 L"], 3, "RETURN", "Surplus")])
    client.post(f"/returns/{number}/approve")
    client.post(f"/returns/{number}/receive")
    first, second = lines(app, number)
    refunds = []
    for row, amount in ((first, "9820"), (second, "2946")):
        receive_and_inspect(client, row["request_number"], receive=False, sellable=row["quantity"])
        response = client.post(f"/returns/{row['request_number']}/refund", data={"amount": amount})
        refunds.append(re.search(r"(RFD-\d+)", response.headers["Location"])[1])
    for refund in refunds:
        client.post(f"/refunds/{refund}/pay", data={"method": "BANK_TRANSFER",
                                                   "transaction_reference": "NEFT-" + refund,
                                                   "confirm": "yes"})
    paid = qall(app, "SELECT amount, status FROM refunds ORDER BY id")
    assert [(r["amount"], r["status"]) for r in paid] == [(Decimal("9820.00"), "PAID"),
                                                         (Decimal("2946.00"), "PAID")]
    assert [r["status"] for r in lines(app, number)] == ["COMPLETED", "COMPLETED"]
    assert "Completed" in page(dist, f"/returns/{number}")


def test_customer_returns_two_products_together(app, client, maker, distributor, dealer):
    dist, dist_user = distributor
    customer, _ = dealer
    product, _, _ = two_line_dealer_order(client, dist, maker)
    set_price(dist, product, "20 L", "5400")
    set_price(dist, product, "4 L", "1200")
    order = customer_buys(app, dist, customer, dist_user, product, [("20 L", 2), ("4 L", 3)])
    ids = items_of(app, order)
    form = page(customer, "/returns/new")
    for text in ("already returned", "Can return", 'name="items"'):
        assert text in form, text
    number = request(customer, [(ids["20 L"], 1, "RETURN", "Wrong shade"),
                                (ids["4 L"], 2, "DAMAGE", "Leaking lid")])
    assert len(lines(app, number)) == 2
    assert number in page(dist, "/returns")
    dist.post(f"/returns/{number}/approve")
    assert [r["status"] for r in lines(app, number)] == ["APPROVED", "APPROVED"]
    dist.post(f"/returns/{number}/receive")
    first, second = lines(app, number)
    receive_and_inspect(dist, first["request_number"], receive=False, sellable=1)
    receive_and_inspect(dist, second["request_number"], receive=False, damaged=2)
    assert free(app, dist_user["id"], "20 L") == 2 and free(app, dist_user["id"], "4 L") == 1

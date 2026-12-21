"""Manufacturer Profit: historical bucket costs, cost breakdown, profit per litre
and per bucket, and the profit/loss explanation. Expected values are worked out
by hand from the recorded batch costs and the bucket prices set in each test.
Run with:
    python -m pytest -v tests/test_manufacturer_profit_costs.py
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from modules import inventory, manufacturer_profit
from modules.reports import Period
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import (PRICE_4L, PRICE_20L, TRANSPORT, act, another_batch,  # noqa: F401
                               distributor, line, place, stocked)

C = Decimal("0.01")


def m(v):
    return Decimal(v).quantize(C, ROUND_HALF_UP)


def deliver(client, dist, maker_user, product, items):
    order = place(dist, maker_user["id"], [line(product, size, n) for size, n in items])
    act(client, order, "accept")
    act(client, order, "dispatch", status="DISPATCHED", **TRANSPORT)
    act(client, order, "dispatch", method="put", status="DELIVERED")
    return order


def figures(app, maker_user):
    with app.app_context():
        return manufacturer_profit.profit(maker_user["id"],
                                          Period("all", date(2000, 1, 1), date.today()))


def per_litre(app, batch):
    """Recorded product cost per litre (production_costs), by hand: raw materials
    (+ older machinery, packaging, other) / quantity; each pack then adds its own
    bucket. Labour, electricity and water are monthly operating expenses."""
    c = q1(app, "SELECT raw_material_cost + machinery_cost + packaging_cost + other_cost "
                "AS product, quantity FROM production_costs WHERE batch_id = %s", (batch["id"],))
    return Decimal(c["product"]) / Decimal(c["quantity"])


def bucket(app, maker_user, litres):
    return q1(app, "SELECT * FROM raw_materials WHERE manufacturer_id = %s AND bucket_litres = %s",
              (maker_user["id"], litres))


def buy_buckets_at(app, maker_user, litres, price):
    """A new purchase of empty buckets at another price (the app's purchase page)."""
    with app.app_context():
        inventory.record_purchase(maker_user["id"], maker_user["id"],
                                  bucket(app, maker_user, litres)["id"], Decimal(10),
                                  "Bucket supplier", unit_price=Decimal(price))


def priced_buckets(app, client, maker_user):
    """Empty buckets bought at real prices before anything is packed."""
    client.get("/manufacturer/packaging")  # creates the bucket materials
    buy_buckets_at(app, maker_user, 20, "50.00")
    buy_buckets_at(app, maker_user, 4, "18.00")


def add_expense(client, batch, category, amount):
    response = client.post(f"/manufacturer/costs/batches/{batch['id']}", data={
        "category": category, "amount": str(amount), "description": "Test",
        "expense_date": date.today().isoformat()})
    assert response.status_code == 302, response.get_data(as_text=True)[-500:]


def older_expense(app, batch, category, amount):
    """An expense of a type that can no longer be entered (machinery, packaging,
    other), as older batches have it."""
    from database.db import execute
    from modules import costs
    with app.app_context():
        execute("INSERT INTO production_expenses (batch_id, manufacturer_id, category, amount) "
                "SELECT id, manufacturer_id, %s, %s FROM production_batches WHERE id = %s",
                (category, amount, batch["id"]))
        b = q1(app, "SELECT manufacturer_id FROM production_batches WHERE id = %s", (batch["id"],))
        costs.save_cost_record(b["manufacturer_id"], batch["id"])


def product_line(f, size):
    return next(p for p in f["products"] if p["pack_size"] == size)


def test_1_bucket_price_change_leaves_history_unchanged(app, client, maker, distributor):
    dist, _ = distributor
    priced_buckets(app, client, maker)
    product, _, batch = stocked(client)
    saved = Decimal("50.00")  # the price when the batch was packed
    item = q1(app, "SELECT pi.* FROM packaging_run_items pi JOIN packaging_runs r ON r.id = pi.run_id "
                   "WHERE r.batch_id = %s AND pi.bucket_litres = 20", (batch["id"],))
    assert (Decimal(item["bucket_unit_cost"]), item["bucket_cost_source"]) == (saved, "PACKING")
    deliver(client, dist, maker, product, [("20 L", 2)])
    before = figures(app, maker)
    unit = m(per_litre(app, batch) * 20 + saved)
    assert product_line(before, "20 L")["unit_cost"] == unit
    buy_buckets_at(app, maker, 20, saved + 500)  # buckets now cost much more
    after = figures(app, maker)
    assert (after["cost"], after["profit"]) == (before["cost"], before["profit"])
    assert product_line(after, "20 L")["unit_cost"] == unit


def test_2_batches_use_their_own_bucket_prices(app, client, maker, distributor):
    dist, _ = distributor
    priced_buckets(app, client, maker)
    product, formulation, first = stocked(client)
    price_a = Decimal("50.00")
    buy_buckets_at(app, maker, 20, "80.00")
    second = another_batch(client, product, formulation, [{"pack_size": "20 L", "packs": 4}])
    # 6 packs: the 4 oldest from the first batch, 2 from the second.
    deliver(client, dist, maker, product, [("20 L", 6)])
    f = figures(app, maker)
    expected = (per_litre(app, first) * 20 + price_a) * 4 + \
               (per_litre(app, second) * 20 + Decimal("80.00")) * 2
    assert f["cost"] == m(expected)
    assert f["breakdown"]["buckets"] == m(price_a * 4 + Decimal("80.00") * 2)
    assert f["gross_profit"] == PRICE_20L * 6 - m(expected)


def test_3_pack_sizes_and_per_litre_per_bucket_figures(app, client, maker, distributor):
    dist, _ = distributor
    priced_buckets(app, client, maker)
    product, _, batch = stocked(client)
    deliver(client, dist, maker, product, [("20 L", 2), ("4 L", 3)])
    f = figures(app, maker)
    cpl = per_litre(app, batch)
    b20, b4 = Decimal("50.00"), Decimal("18.00")
    big, small = product_line(f, "20 L"), product_line(f, "4 L")
    # Per bucket: paint x size + bucket.
    assert big["unit_cost"] == m(cpl * 20 + b20)
    assert small["unit_cost"] == m(cpl * 4 + b4)
    # Per litre: (paint x size + bucket) / size; selling price per litre likewise.
    assert big["cost_per_litre"] == m((cpl * 20 + b20) / 20)
    assert small["cost_per_litre"] == m((cpl * 4 + b4) / 4)
    assert big["price_per_litre"] == m(PRICE_20L / 20)
    assert big["profit_per_litre"] == m(PRICE_20L / 20) - m((cpl * 20 + b20) / 20)
    assert big["profit_per_pack"] == PRICE_20L - m(cpl * 20 + b20)
    assert small["profit_per_pack"] == PRICE_4L - m(cpl * 4 + b4)
    total = PRICE_20L * 2 + PRICE_4L * 3 - m((cpl * 20 + b20) * 2) - m((cpl * 4 + b4) * 3)
    assert f["gross_profit"] == total
    # The breakdown adds up to the total cost.
    assert abs(sum(f["breakdown"].values()) - f["cost"]) <= Decimal("0.02")
    # Explanation for each product (profit or loss, per litre and per bucket).
    e = big["explanation"]
    gap = big["profit_per_litre"]
    if gap < 0:
        assert e["loss"] and f"₹{-gap:,.2f} higher than your selling price per litre" in e["text"]
    else:
        assert e["profitable"] and f"₹{gap:,.2f} higher than your manufacturing cost" in e["text"]
    assert "Largest costs: Raw materials" in e["text"]


def test_4_5_expenses_in_breakdown_and_buckets_not_counted_twice(app, client, maker, distributor):
    dist, _ = distributor
    priced_buckets(app, client, maker)
    product, _, batch = stocked(client)
    older_expense(app, batch, "LABOUR", "500")  # an earlier batch expense
    deliver(client, dist, maker, product, [("20 L", 1)])
    f = figures(app, maker)
    quantity = Decimal(q1(app, "SELECT quantity FROM production_costs WHERE batch_id = %s",
                          (batch["id"],))["quantity"])
    b20 = Decimal("50.00")
    # A batch labour charge is not a product cost: labour is a monthly expense.
    assert "labour" not in f["breakdown"] and quantity
    assert f["breakdown"]["buckets"] == m(b20)
    assert product_line(f, "20 L")["unit_cost"] == m(per_litre(app, batch) * 20 + b20)
    # A recorded Packaging expense (older batches) already covers the buckets:
    # they are not added again.
    older_expense(app, batch, "PACKAGING", "300")
    f = figures(app, maker)
    assert f["breakdown"]["buckets"] == 0
    assert f["breakdown"]["packaging"] == m(Decimal(300) / quantity * 20)
    assert product_line(f, "20 L")["unit_cost"] == m(per_litre(app, batch) * 20)
    b = f["batches"][0]
    assert b["buckets_in_expense"] and not b["recorded"]["machinery"]
    html = client.get("/manufacturer/profit?period=all").get_data(as_text=True)
    for text in ("Product cost breakdown", "Batch cost breakdown", "Not recorded",
                 "in packaging", "Cost / litre", "Profit / bucket", "Cost breakdown"):
        assert text in html, text


def test_15_pdf_uses_the_page_figures(app, client, maker, distributor):
    dist, _ = distributor
    priced_buckets(app, client, maker)
    product, _, _ = stocked(client)
    deliver(client, dist, maker, product, [("20 L", 2)])
    f = figures(app, maker)
    from flask_login import login_user  # noqa: F401
    with app.test_request_context():
        user = type("U", (), {"company_name": "ABC", "full_name": "X", "email": "x@y",
                              "role": "MANUFACTURER"})()
        data = manufacturer_profit.report(f, Period("all", date(2000, 1, 1), date.today()), user)
    tables = {t["id"]: t for t in data["sections"][0]["tables"]}
    assert tables["products"]["rows"][0]["profit"] == f["products"][0]["profit"]
    assert tables["breakdown"]["rows"][-1]["amount"] == f["cost"]
    assert {r["category"] for r in tables["breakdown"]["rows"]} >= {
        "Raw materials", "Empty buckets", "Total product cost"}
    statement = {r["item"] for r in tables["statement"]["rows"]}
    assert {"Total sales revenue", "Labour charges", "Electricity charges", "Water charges",
            "Total expenses"} <= statement
    assert any("PROFIT -" in n or "LOSS -" in n for n in data["sections"][0]["notes"])
    pdf = client.get("/manufacturer/profit/pdf?period=all")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")

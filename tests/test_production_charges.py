"""Production & Cost: raw material and bucket costs are calculated; labour,
electricity and water are not entered per batch (they are Operating Expenses);
the Profit & Loss charges only the packs actually sold.

The example batch, worked out by hand:
    raw materials   20 L x 100 + 35 L x 0 + 15 kg x 300 + 20 kg x 50 + 5 L x 100 = 8,000
    empty buckets   4 x 20 L at 50 + 5 x 4 L at 18                             =   290
    total production cost                                                       = 8,290
    paint cost (before buckets) 8,000 / 100 L = 80 per L
    one 20 L pack = 80 x 20 + 50 = 1,650      one 4 L pack = 80 x 4 + 18 = 338
    check: 4 x 1,650 + 5 x 338 = 8,290
Run with:
    python -m pytest -v tests/test_production_charges.py
"""
from decimal import Decimal

from tests.test_manufacturer_profit_costs import (buy_buckets_at, deliver, figures,  # noqa: F401
                                                  older_expense, priced_buckets, product_line)
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import (EXAMPLE_PRICES, _set_prices, approve_quality, complete,
                               new_batch, pack_in_buckets, planned_consumption, q1,
                               setup_recipe, start, stock_buckets)
from tests.test_phase6 import PRICE_20L, distributor  # noqa: F401  (fixture)

PACKS = [{"pack_size": "20 L", "packs": 4}, {"pack_size": "4 L", "packs": 5}]


def example(app, client, maker_user, pack=True):
    """The example batch: completed and (with ``pack``) quality-approved and packed."""
    product, materials, formulation = setup_recipe(client)
    _set_prices(app, materials, EXAMPLE_PRICES)
    priced_buckets(app, client, maker_user)
    batch = new_batch(client, product, formulation, 100)
    start(client, batch["id"])
    complete(client, batch["id"], PACKS, planned_consumption(batch), pack=pack)
    return product, materials, batch


def record(app, batch):
    return q1(app, "SELECT * FROM production_costs WHERE batch_id = %s", (batch["id"],))


def sheet(client, batch):
    return client.get(f"/api/costs/batches/{batch['id']}").get_json()["data"]


def test_production_and_cost_has_no_labour_electricity_or_water_entry(app, client, maker):
    _, _, batch = example(app, client, maker)
    url = f"/manufacturer/costs/batches/{batch['id']}"
    html = client.get(url).get_data(as_text=True)
    for gone in ("Add a charge", "Labour charges", "Electricity charges", "Water charges",
                 'name="amount"'):
        assert gone not in html, gone
    assert "Operating Expenses" in html  # where they are entered now
    for category in ("LABOUR", "ELECTRICITY", "WATER"):
        assert client.post(url, data={"category": category, "amount": "10"}).status_code == 405
        assert client.post(f"/api/costs/batches/{batch['id']}/expenses",
                           json={"category": category, "amount": 10}).status_code == 400
    assert q1(app, "SELECT COUNT(*) AS n FROM production_expenses")["n"] == 0
    listing = client.get("/manufacturer/costs").get_data(as_text=True)
    assert "Operating Expenses" in listing


def test_raw_material_and_bucket_costs_are_calculated(app, client, maker):
    _, _, batch = example(app, client, maker)
    data = sheet(client, batch)
    assert data["raw_material_cost"] == 8000.0
    assert data["total_cost"] == 8290.0 and data["cost_per_unit"] == 82.90
    packs = {p["pack_size"]: p["cost_per_pack"] for p in data["packs"]}
    assert packs == {"20 L": 1650.0, "4 L": 338.0}
    assert 4 * packs["20 L"] + 5 * packs["4 L"] == data["total_cost"]
    c = record(app, batch)
    assert (c["raw_material_cost"], c["bucket_cost"], c["labour_cost"], c["electricity_cost"],
            c["water_cost"], c["total_cost"]) == tuple(Decimal(v) for v in (
                "8000.00", "290.00", "0.00", "0.00", "0.00", "8290.00"))
    html = client.get(f"/manufacturer/costs/batches/{batch['id']}").get_data(as_text=True)
    for text in ("Empty bucket cost", "₹290.00", "₹8,290.00", "₹1,650.00 per pack",
                 "₹338.00 per pack"):
        assert text in html, text


def test_bucket_cost_is_added_when_the_batch_is_packed(app, client, maker):
    _, _, batch = example(app, client, maker, pack=False)
    c = record(app, batch)
    assert (c["bucket_cost"], c["total_cost"]) == (Decimal("0.00"), Decimal("8000.00"))
    approve_quality(client, batch["id"])
    stock_buckets(client)  # more buckets in stock: a stock adjustment keeps the price
    pack_in_buckets(client, batch["id"], PACKS)
    c = record(app, batch)
    assert (c["bucket_cost"], c["total_cost"]) == (Decimal("290.00"), Decimal("8290.00"))


def test_old_batch_costs_keep_their_prices(app, client, maker):
    _, materials, batch = example(app, client, maker)
    _set_prices(app, materials, {key: 9999 for key in EXAMPLE_PRICES})
    buy_buckets_at(app, maker, 20, "500.00")
    buy_buckets_at(app, maker, 4, "300.00")
    assert sheet(client, batch)["total_cost"] == 8290.0


def test_earlier_batch_expenses_are_kept(app, client, maker):
    """Batches that already had expenses keep them (shown read-only)."""
    _, _, batch = example(app, client, maker)
    older_expense(app, batch, "WATER", "250")
    c = record(app, batch)
    assert (c["water_cost"], c["total_cost"]) == (Decimal("250.00"), Decimal("8540.00"))
    html = client.get(f"/manufacturer/costs/batches/{batch['id']}").get_data(as_text=True)
    assert "Earlier batch expenses" in html and "₹250.00" in html


def test_profit_charges_only_the_packs_sold(app, client, maker, distributor):
    dist, _ = distributor
    product, _, batch = example(app, client, maker)
    deliver(client, dist, maker, product, [("20 L", 2)])  # 2 of the 9 packs sold
    f = figures(app, maker)
    assert f["sales"] == PRICE_20L * 2
    assert f["cost"] == Decimal("3300.00")  # 2 x 1,650 - not the batch's 8,290
    assert f["gross_profit"] == PRICE_20L * 2 - Decimal("3300.00")
    assert f["breakdown"]["buckets"] == Decimal("100.00")  # 2 x 50
    assert list(f["categories"]) == ["raw", "buckets"]
    assert product_line(f, "20 L")["unit_cost"] == Decimal("1650.00")
    assert f["profit"] == f["gross_profit"] - f["operating"]["total"]

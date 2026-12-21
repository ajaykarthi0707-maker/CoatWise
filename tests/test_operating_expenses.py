"""Manufacturer -> Operating Expenses (labour, electricity, water; weekly or
monthly) and the Profit & Loss. Weekly = monthly / 4; each month has 4 weeks
(days 1-7, 8-14, 15-21, 22-end). Expected values are worked out by hand.
Run with:
    python -m pytest -v tests/test_operating_expenses.py
"""
from datetime import date
from decimal import Decimal

from modules import manufacturer_profit, operating_expenses as opex
from tests.test_manufacturer_profit_costs import deliver, figures
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase4 import q1
from tests.test_phase6 import distributor, stocked  # noqa: F401  (fixture)

TODAY = date(2026, 12, 21)
D = Decimal
NOV = date(2026, 11, 1)


def began(app, maker_user, when="2026-01-15 09:00:00"):
    """The manufacturer started using CoatWise on ``when``."""
    from database.db import execute
    with app.app_context():
        execute("UPDATE users SET created_at = %s WHERE id = %s", (when, maker_user["id"]))


def charges(app, maker_user, start, end, today=TODAY):
    with app.app_context():
        return opex.charges(maker_user["id"], start, end, today)


def nov(app, maker_user, a=1, b=30):
    return charges(app, maker_user, date(2026, 11, a), date(2026, 11, b))


def weekly(client, key, amount, start, end, expected=302):
    response = client.post(f"/manufacturer/operating-expenses/{key}", data={
        "form": "weekly", "amount": str(amount), "week_start": start, "week_end": end,
        "description": "Test week"})
    assert response.status_code == expected, response.get_data(as_text=True)[-800:]
    return response


def monthly(client, key, amount, month, year, expected=302):
    response = client.post(f"/manufacturer/operating-expenses/{key}", data={
        "form": "monthly", "amount": str(amount), "month": str(month), "year": str(year),
        "description": "Test month"})
    assert response.status_code == expected, response.get_data(as_text=True)[-800:]
    return response


def default(client, key, amount, per="MONTH", month=None, expected=302):
    response = client.post(f"/manufacturer/operating-expenses/{key}", data={
        "form": "default", "default_amount": str(amount), "per": per,
        "effective_month": month or date.today().strftime("%Y-%m")})
    assert response.status_code == expected, response.get_data(as_text=True)[-800:]
    return response


# --- Defaults and the /4 rule -------------------------------------------------------------
def test_defaults_monthly_and_weekly(app, client, maker):
    began(app, maker)
    month = nov(app, maker)
    assert dict(month["amounts"]) == {"labour": D("20000.00"), "electricity": D("10000.00"),
                                      "water": D("5000.00")}
    assert month["total"] == D("35000.00") and month["months"][0]["source"] == "Default"
    # One week = monthly / 4: 5,000 + 2,500 + 1,250 = 8,750.
    week = nov(app, maker, 8, 14)
    assert dict(week["amounts"]) == {"labour": D("5000.00"), "electricity": D("2500.00"),
                                     "water": D("1250.00")}
    assert week["total"] == D("8750.00")
    # The 4 weeks of a month add up to the month exactly (week 4 is 22-30).
    weeks = [nov(app, maker, a, b)["total"] for a, b in ((1, 7), (8, 14), (15, 21), (22, 30))]
    assert weeks == [D("8750.00")] * 4 and sum(weeks) == D("35000.00")
    # The month in progress, up to today, is charged its month once.
    assert charges(app, maker, date(2026, 12, 1), TODAY)["total"] == D("35000.00")


def test_nothing_before_the_business_began_or_after_this_month(app, client, maker):
    began(app, maker, "2026-10-10 10:00:00")
    whole = charges(app, maker, date(2000, 1, 1), TODAY)  # "All time"
    assert [m["label"] for m in whole["months"]] == ["Oct 2026", "Nov 2026", "Dec 2026"]
    assert whole["total"] == D("105000.00")
    assert charges(app, maker, date(2026, 9, 1), date(2026, 9, 30))["total"] == 0
    assert charges(app, maker, date(2026, 12, 1), date(2027, 3, 31))["total"] == D("35000.00")


# --- Entries -------------------------------------------------------------------------------
def test_monthly_entry_replaces_the_default_for_that_month(app, client, maker):
    began(app, maker)
    monthly(client, "labour", 24000, 11, 2026)
    month = nov(app, maker)
    assert month["amounts"]["labour"] == D("24000.00")
    assert month["total"] == D("39000.00")  # 24,000 + 10,000 + 5,000
    assert nov(app, maker, 8, 14)["amounts"]["labour"] == D("6000.00")  # 24,000 / 4
    assert charges(app, maker, date(2026, 10, 1), date(2026, 10, 31))["amounts"]["labour"] == \
        D("20000.00")  # other months keep the default


def test_weekly_entries_and_default_weeks_make_the_month(app, client, maker):
    began(app, maker)
    weekly(client, "electricity", 3000, "2026-11-02", "2026-11-08")  # starts in week 1
    weekly(client, "electricity", 2000, "2026-11-16", "2026-11-22")  # starts in week 3
    # 3,000 + 2,500 (default week) + 2,000 + 2,500 (default week) = 10,000
    assert nov(app, maker)["amounts"]["electricity"] == D("10000.00")
    assert nov(app, maker, 1, 7)["amounts"]["electricity"] == D("3000.00")
    assert nov(app, maker, 15, 21)["amounts"]["electricity"] == D("2000.00")
    weekly(client, "electricity", 4000, "2026-11-09", "2026-11-15")  # week 2
    weekly(client, "electricity", 4500, "2026-11-23", "2026-11-29")  # week 4
    assert nov(app, maker)["amounts"]["electricity"] == D("13500.00")  # all four entered
    # Monthly equivalent of a weekly amount = x 4 (shown on the page).
    html = client.get("/manufacturer/operating-expenses/electricity").get_data(as_text=True)
    assert "₹12,000.00" in html and "₹3,000.00" in html


def test_a_month_is_never_counted_twice(app, client, maker):
    began(app, maker)
    monthly(client, "water", 6000, 11, 2026)
    page = weekly(client, "water", 1500, "2026-11-09", "2026-11-15", expected=400)
    assert "already covers November 2026" in page.get_data(as_text=True)
    monthly(client, "water", 7000, 11, 2026, expected=400)  # a second monthly entry
    weekly(client, "labour", 5000, "2026-11-09", "2026-11-15")
    monthly(client, "labour", 21000, 11, 2026, expected=400)  # weekly entries exist
    weekly(client, "labour", 5200, "2026-11-10", "2026-11-14", expected=400)  # same week 2
    assert nov(app, maker)["amounts"]["water"] == D("6000.00")
    assert q1(app, "SELECT COUNT(*) AS n FROM operating_expense_entries")["n"] == 2


def test_entry_validation(app, client, maker):
    weekly(client, "labour", -5, "2026-11-02", "2026-11-08", expected=400)
    weekly(client, "labour", 100, "2026-11-08", "2026-11-02", expected=400)  # ends first
    weekly(client, "labour", 100, "2026-11-01", "2026-11-12", expected=400)  # > 7 days
    monthly(client, "labour", "abc", 11, 2026, expected=400)
    monthly(client, "labour", 100, 13, 2026, expected=400)
    assert q1(app, "SELECT COUNT(*) AS n FROM operating_expense_entries")["n"] == 0


def test_editing_keeps_the_earlier_amount_in_history(app, client, maker):
    began(app, maker)
    monthly(client, "labour", 24000, 11, 2026)
    first = q1(app, "SELECT id FROM operating_expense_entries")["id"]
    response = client.post(f"/manufacturer/operating-expenses/labour/entries/{first}/edit",
                           data={"amount": "26000", "month": "11", "year": "2026",
                                 "description": "Overtime"})
    assert response.status_code == 302
    assert nov(app, maker)["amounts"]["labour"] == D("26000.00")
    rows = {r["status"]: r for r in [
        q1(app, "SELECT * FROM operating_expense_entries WHERE id = %s", (first,)),
        q1(app, "SELECT * FROM operating_expense_entries WHERE status = 'ACTIVE'")]}
    assert rows["REPLACED"]["amount"] == D("24000.00")
    assert rows["ACTIVE"]["amount"] == D("26000.00")
    assert rows["REPLACED"]["replaced_by"] == rows["ACTIVE"]["id"]
    history = client.get("/manufacturer/operating-expenses/history").get_data(as_text=True)
    assert "₹24,000.00" in history and "₹26,000.00" in history and "Replaced" in history
    # A replaced entry cannot be edited again.
    again = client.post(f"/manufacturer/operating-expenses/labour/entries/{first}/edit",
                        data={"amount": "1", "month": "11", "year": "2026"})
    assert again.status_code == 302
    assert nov(app, maker)["amounts"]["labour"] == D("26000.00")


def test_changing_a_default_keeps_past_months(app, client, maker):
    began(app, maker)
    november = nov(app, maker)["total"]
    default(client, "labour", 22000)                         # from this month, monthly
    default(client, "water", 1500, per="WEEK")               # weekly 1,500 -> 6,000 a month
    this_month = date.today().replace(day=1)
    with app.app_context():
        amounts, _ = opex.defaults_for(maker["id"], this_month)
        old, _ = opex.defaults_for(maker["id"], date(2026, 1, 1))
    assert (amounts["labour"], amounts["electricity"], amounts["water"]) == (
        D("22000.00"), D("10000.00"), D("6000.00"))
    assert old == opex.DEFAULTS
    if this_month > NOV:
        assert nov(app, maker)["total"] == november == D("35000.00")
    default(client, "labour", 1, month="2020-01", expected=400)  # past month refused
    html = client.get("/manufacturer/operating-expenses/labour").get_data(as_text=True)
    assert "₹22,000.00" in html and "₹5,500.00" in html  # monthly and weekly (/ 4)


# --- Profit & Loss ---------------------------------------------------------------------------
def test_statement_of_the_specification_example():
    lines = manufacturer_profit.statement(
        {"raw": D("25000"), "buckets": D("10000")}, D("100000"), D("35000"), D("65000"),
        {"amounts": {"labour": D("20000"), "electricity": D("10000"), "water": D("5000")},
         "total": D("35000")}, D("30000"))
    amounts = {label: amount for label, amount, _ in lines}
    assert amounts["Total sales revenue"] == D("100000")
    assert amounts["Raw materials cost"] == D("25000")
    assert amounts["Empty buckets cost"] == D("10000")
    assert (amounts["Labour charges"], amounts["Electricity charges"],
            amounts["Water charges"]) == (D("20000"), D("10000"), D("5000"))
    assert amounts["Total expenses"] == D("70000")
    assert amounts["Net profit"] == D("30000")


def test_profit_and_loss_uses_the_operating_expenses(app, client, maker, distributor):
    dist, _ = distributor
    product, _, _ = stocked(client)
    deliver(client, dist, maker, product, [("20 L", 2)])
    today = date.today()
    f = figures(app, maker)  # all time: the account was created this month
    assert f["operating"]["total"] == D("35000.00")
    assert f["profit"] == f["sales"] - f["cost"] - D("35000.00")
    assert f["months"][0]["operating"] == D("35000.00") and f["months"][0]["net"] == f["profit"]
    # A monthly labour entry for this month changes the P&L.
    monthly(client, "labour", 26000, today.month, today.year)
    after = figures(app, maker)
    assert after["operating"]["total"] == D("41000.00")
    assert after["profit"] == f["profit"] - D("6000.00")
    html = client.get("/manufacturer/profit?period=this_month").get_data(as_text=True)
    for text in ("Profit &amp; Loss statement", "Labour charges", "₹26,000.00", "₹41,000.00",
                 "Entered amounts"):
        assert text in html, text
    assert client.get("/manufacturer/profit/pdf?period=this_month").data.startswith(b"%PDF")


# --- Pages and access ------------------------------------------------------------------------
def test_the_four_sections(app, client, maker):
    for path, text in (("labour", "Labour charges"), ("electricity", "Electricity charges"),
                       ("water", "Water charges"), ("history", "Expense History")):
        page = client.get(f"/manufacturer/operating-expenses/{path}")
        assert page.status_code == 200 and text in page.get_data(as_text=True), path
    html = client.get("/manufacturer/operating-expenses/labour").get_data(as_text=True)
    for text in ("Weekly expense", "Monthly expense", "Week start date", "Week end date",
                 "Expense amount (₹)", "Description", "₹20,000.00", "₹5,000.00",
                 "Built-in default"):
        assert text in html, text
    subs = ["Labour Charges", "Electricity Charges", "Water Charges", "Expense History"]
    for sub in subs:
        assert sub in html, sub
    # The old address leads here.
    old = client.get("/manufacturer/profit/expenses")
    assert old.status_code == 302 and old.location.endswith("/manufacturer/operating-expenses/labour")


def test_only_the_manufacturer_can_open_it(app, distributor):
    dist, _ = distributor
    for path in ("labour", "electricity", "water", "history"):
        assert dist.get(f"/manufacturer/operating-expenses/{path}").status_code in (302, 403)
    dist.post("/manufacturer/operating-expenses/labour", data={
        "form": "monthly", "amount": "1", "month": "1", "year": "2026"})
    with app.app_context():
        from database.db import query_one
        assert query_one("SELECT COUNT(*) AS n FROM operating_expense_entries")["n"] == 0

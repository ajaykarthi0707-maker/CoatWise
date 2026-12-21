"""Manufacturer Profit & Loss: what the manufacturer earns on paint sold to dealers.

Built like Dealer Profit (modules/distributor_stock.profit) and the Reports page
(date range, PDF):

    Net profit = sales revenue - raw material cost - empty bucket cost
                 - labour - electricity - water charges

* Raw material and bucket cost: of the packs sold (below).
* Labour, electricity and water: the monthly operating expenses
  (modules/operating_expenses: defaults 20,000 / 10,000 / 5,000, editable),
  charged for the period. Charges entered on a batch's cost sheet are not
  deducted here as well, so nothing is counted twice.

* Sales: delivered dealer orders (DISTRIBUTOR_PURCHASE), at the price agreed on
  the order. Pending, rejected and cancelled orders are not sales.
* Product cost of a pack, by category, all from recorded data:
    raw materials (and machinery, packaging and other expenses on older
    batches) - the batch's recorded figures (production_costs) per litre x the
    pack size, so a part-sold batch is charged only for the litres sold;
    empty bucket - the bucket's purchase price saved when the lot was packed
    (packaging_run_items.bucket_unit_cost: never today's price). When the batch
    already has a recorded Packaging expense, buckets are taken to be in it and
    are not added again.
  Each pack is costed once, from the lot (and so the batch) it was shipped from
  (order allocations); unsold stock costs nothing here.
* Returns from dealers, once inspected (as Dealer Profit): a pack back in
  SELLABLE stock reverses its sale and its cost; a pack not fit for sale reverses
  its sale while its cost stays a loss. The sale is reduced by the refund paid,
  or by the full price when nothing was refunded.
* Payments: received = payments the manufacturer verified; pending = the rest of
  the invoices (never counted as received). Refunds = refunds paid to dealers.
Dates: a sale belongs to the day its order was delivered.
"""
from collections import OrderedDict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, Response, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import query_all, query_one
from modules import operating_expenses, report_export
from modules.catalog_common import PRICE_PLACES, convert, fmt_money
from modules.reports import PERIODS, kpi, parse_period, section, table
from modules.role_management import ROLE_MANUFACTURER, role_required

manufacturer_profit_bp = Blueprint("manufacturer_profit", __name__)

ZERO = Decimal("0")

# One row per allocation (lot shipped) of a delivered dealer order of the manufacturer.
_SOLD = (
    "SELECT i.id AS item_id, i.product_id, i.product_name, i.product_code, i.pack_size, "
    "i.pack_quantity, i.pack_unit, i.quantity AS line_quantity, i.unit_price, "
    "o.delivered_at, a.quantity AS packs, g.id AS lot_id, g.batch_id "
    "FROM order_items i JOIN orders o ON o.id = i.order_id "
    "JOIN order_allocations a ON a.order_item_id = i.id AND a.status = 'DISPATCHED' "
    "JOIN finished_goods_inventory g ON g.id = a.finished_good_id "
    "WHERE o.supplier_id = %s AND o.order_type = 'DISTRIBUTOR_PURCHASE' "
    "AND o.status = 'DELIVERED' AND o.delivered_at >= %s AND o.delivered_at < %s "
    "ORDER BY o.delivered_at, i.id, a.id"
)

# Inspected returns of a line: packs back on sale, packs written off, money given back.
_RETURNS = (
    "SELECT "
    "COALESCE(SUM(COALESCE(r.qty_sellable, IF(r.request_type = 'RETURN', r.quantity, 0))), 0) "
    "  AS returned, "
    "COALESCE(SUM(r.quantity - COALESCE(r.qty_sellable, "
    "  IF(r.request_type = 'RETURN', r.quantity, 0))), 0) AS damaged, "
    "COALESCE(SUM(COALESCE((SELECT f.amount FROM refunds f WHERE f.return_request_id = r.id "
    "  AND f.status = 'PAID'), r.quantity * %s)), 0) AS given_back "
    "FROM return_requests r WHERE r.order_item_id = %s AND r.status IN ('INSPECTED', 'COMPLETED')"
)

# Cost categories: key -> (label, production_costs column or None for buckets).
# Labour, electricity and water are not here: they are the monthly operating
# expenses of the Profit & Loss, charged for the period.
CATEGORIES = OrderedDict([
    ("raw", ("Raw materials", "raw_material_cost")),
    ("buckets", ("Empty buckets", None)),
    ("machinery", ("Machinery", "machinery_cost")),
    ("packaging", ("Packaging expenses", "packaging_cost")),
    ("other", ("Other expenses", "other_cost")),
])
# Expense types that can no longer be entered: shown only when a batch has them.
OLDER = ("machinery", "packaging", "other")
_LITRES = {"L": Decimal("1"), "ml": Decimal("0.001")}


def _money(value):
    return Decimal(value).quantize(PRICE_PLACES, ROUND_HALF_UP)


def _zero_cats():
    return OrderedDict((k, ZERO) for k in CATEGORIES)


def batch_costs(batch_id):
    """A batch's recorded costs: totals per category and per litre (per batch
    unit), with the empty buckets of every packing run at their saved price.
    None when the batch has no cost record."""
    c = query_one("SELECT c.*, b.batch_code, b.product_id, p.product_name, p.product_code "
                  "FROM production_costs c JOIN production_batches b ON b.id = c.batch_id "
                  "JOIN products p ON p.id = b.product_id WHERE c.batch_id = %s", (batch_id,))
    if c is None:
        return None
    items = query_all(
        "SELECT pi.bucket_litres, pi.buckets, pi.bucket_unit_cost, pi.bucket_cost_source "
        "FROM packaging_run_items pi JOIN packaging_runs r ON r.id = pi.run_id "
        "WHERE r.batch_id = %s ORDER BY pi.bucket_litres", (batch_id,))
    buckets_in_expense = Decimal(c["packaging_cost"]) > 0
    totals = OrderedDict()
    for key, (_, column) in CATEGORIES.items():
        if column:
            totals[key] = Decimal(c[column])
    bucket_total = sum((Decimal(i["bucket_unit_cost"] or 0) * i["buckets"] for i in items), ZERO)
    totals["buckets"] = ZERO if buckets_in_expense else bucket_total
    quantity = Decimal(c["quantity"])
    sizes = OrderedDict()
    for i in items:
        s = sizes.setdefault(i["bucket_litres"], {"buckets": 0, "cost": ZERO, "backfill": False})
        s["buckets"] += i["buckets"]
        s["cost"] += Decimal(i["bucket_unit_cost"] or 0) * i["buckets"]
        s["backfill"] |= i["bucket_cost_source"] == "BACKFILL"
    for size, s in sizes.items():
        s["unit_cost"] = _money(s["cost"] / s["buckets"]) if s["buckets"] else None
    return {
        "batch_id": batch_id, "batch_code": c["batch_code"], "product_name": c["product_name"],
        "product_code": c["product_code"], "quantity": quantity, "unit": c["unit"],
        "totals": totals, "total": sum(totals.values(), ZERO),
        "per_unit": OrderedDict((k, v / quantity if quantity else ZERO) for k, v in totals.items()),
        # A category with nothing recorded for the batch is shown as "not recorded".
        "recorded": OrderedDict((k, (bool(items) and not buckets_in_expense) if k == "buckets"
                                 else v > 0) for k, v in totals.items()),
        "buckets_in_expense": buckets_in_expense and bool(items),
        "bucket_sizes": sizes, "bucket_backfill": any(s["backfill"] for s in sizes.values()),
    }


def lot_bucket_cost(lot_id):
    """Saved price of one empty bucket of a lot (weighted over its packing runs),
    or None when the lot was not packed in buckets."""
    row = query_one(
        "SELECT SUM(buckets * bucket_unit_cost) AS cost, SUM(buckets) AS n "
        "FROM packaging_run_items WHERE finished_good_id = %s AND bucket_unit_cost IS NOT NULL",
        (lot_id,))
    return (Decimal(row["cost"]) / Decimal(row["n"])) if row and row["n"] else None


def pack_costs(row, batch):
    """Manufacturing cost of one pack of a lot, per category, or None when its
    batch has no recorded cost."""
    if batch is None:
        return None
    size = Decimal(convert(row["pack_quantity"], row["pack_unit"], batch["unit"]))
    cats = OrderedDict((k, batch["per_unit"][k] * size) for k in CATEGORIES if k != "buckets")
    bucket = lot_bucket_cost(row["lot_id"])
    cats["buckets"] = ZERO if batch["buckets_in_expense"] or bucket is None else bucket
    return OrderedDict((k, cats[k]) for k in CATEGORIES)


def pack_cost(row, batch=None):
    """Total manufacturing cost of one pack (see pack_costs)."""
    cats = pack_costs(row, batch if batch is not None else batch_costs(row["batch_id"]))
    return None if cats is None else sum(cats.values(), ZERO)


def explain(p):
    """Plain-language reason for a product's profit or loss (simple arithmetic)."""
    if not p["packs"] or p["cost_per_litre"] is None:
        return None
    gap = p["profit_per_litre"]
    unit = "litre" if p["litres_known"] else "unit"
    top = sorted(((v, CATEGORIES[k][0]) for k, v in p["sold_categories"].items() if v > 0),
                 reverse=True)
    total = sum((v for v, _ in top), ZERO)
    drivers = ", ".join(f"{label} {fmt_money(v / p['litres'])} per {unit} "
                        f"({_money(v / total * 100)}%)" for v, label in top[:2]) if total else ""
    if gap < 0:
        text = (f"Your manufacturing cost is {fmt_money(-gap)} higher than your selling price "
                f"per {unit} ({fmt_money(-p['profit_per_pack'])} per bucket).")
    elif gap > 0:
        text = (f"Your selling price is {fmt_money(gap)} higher than your manufacturing cost "
                f"per {unit} ({fmt_money(p['profit_per_pack'])} per bucket).")
    else:
        text = f"Your selling price equals your manufacturing cost per {unit}."
    if drivers:
        text += f" Largest costs: {drivers}."
    return {"profitable": gap > 0, "loss": gap < 0, "text": text}


def profit(manufacturer_id, period):
    """Figures for the period: totals, cost breakdown, one line per product and
    pack size, the batches behind them, and the same per day and per month."""
    rows = query_all(_SOLD, (manufacturer_id, period.start_dt, period.end_dt))
    batches, lines = OrderedDict(), OrderedDict()
    for row in rows:
        if row["batch_id"] not in batches:
            batches[row["batch_id"]] = batch_costs(row["batch_id"])
        cats = pack_costs(row, batches[row["batch_id"]])
        line = lines.setdefault(row["item_id"], dict(row, cats=_zero_cats(), cost_missing=False,
                                                     batches=set()))
        line["batches"].add(row["batch_id"])
        if cats is None:
            line["cost_missing"] = True
            continue
        for k, v in cats.items():
            line["cats"][k] += v * int(row["packs"])
    products, days, weeks, months = OrderedDict(), OrderedDict(), OrderedDict(), OrderedDict()
    breakdown = _zero_cats()
    missing = 0
    for line in lines.values():
        back = query_one(_RETURNS, (line["unit_price"], line["item_id"]))
        quantity = int(line["line_quantity"])
        returned, damaged = int(back["returned"]), int(back["damaged"])
        sold = max(quantity - returned - damaged, 0)
        sales = Decimal(line["unit_price"]) * quantity - Decimal(back["given_back"])
        kept = Decimal(max(quantity - returned, 0)) / quantity if quantity else ZERO
        sold_share = Decimal(sold) / quantity if quantity else ZERO
        cost = sum(line["cats"].values(), ZERO) * kept  # written-off packs stay a cost
        missing += int(line["cost_missing"])
        key = (line["product_id"], line["pack_size"])
        per = _LITRES.get(line["pack_unit"])
        p = products.setdefault(key, {
            "product_id": line["product_id"], "product_name": line["product_name"],
            "product_code": line["product_code"], "pack_size": line["pack_size"],
            "pack_litres": Decimal(line["pack_quantity"]) * per if per else Decimal(
                line["pack_quantity"]),
            "litres_known": per is not None, "packs": 0, "sales": ZERO, "cost": ZERO,
            "cost_of_sold": ZERO, "returned": 0, "damaged": 0, "cost_missing": False,
            "categories": _zero_cats(), "sold_categories": _zero_cats(), "batches": set()})
        p["packs"] += sold
        p["returned"] += returned
        p["damaged"] += damaged
        p["sales"] += sales
        p["cost"] += cost
        p["batches"] |= line["batches"]
        for k, v in line["cats"].items():
            p["categories"][k] += v * kept
            p["sold_categories"][k] += v * sold_share
            breakdown[k] += v * kept
        p["cost_of_sold"] += sum(line["cats"].values(), ZERO) * sold_share
        p["cost_missing"] |= line["cost_missing"]
        when = line["delivered_at"]
        monday = (when.date() - timedelta(days=when.weekday())).isoformat()
        for bucket, label in ((days, when.strftime("%Y-%m-%d")), (weeks, monday),
                              (months, when.strftime("%Y-%m"))):
            b = bucket.setdefault(label, {"period": label, "packs": 0, "sales": ZERO, "cost": ZERO})
            b["packs"] += sold
            b["sales"] += sales
            b["cost"] += cost
    # Operating expenses of the period, month by month (every month charged,
    # with or without sales).
    operating = operating_expenses.charges(manufacturer_id, period.start, period.end)
    for m in operating["months"]:
        months.setdefault(m["month"].strftime("%Y-%m"), {
            "period": m["month"].strftime("%Y-%m"), "packs": 0, "sales": ZERO, "cost": ZERO})
    months = OrderedDict(sorted(months.items()))
    by_month = {m["month"].strftime("%Y-%m"): m for m in operating["months"]}
    for label, b in months.items():
        b["operating"] = by_month[label]["total"] if label in by_month else ZERO
    for label, b in weeks.items():  # the week's share, inside the period
        monday = date.fromisoformat(label)
        b["to"] = min(monday + timedelta(days=6), period.end)
        b["from"] = max(monday, period.start)
        b["operating"] = operating_expenses.charges(
            manufacturer_id, b["from"], b["to"])["total"]
    for b in days.values():
        b["operating"] = None  # daily figures are before operating expenses
    for group in list(products.values()) + list(days.values()) + list(weeks.values()) \
            + list(months.values()):
        group["sales"], group["cost"] = _money(group["sales"]), _money(group["cost"])
        group["profit"] = group["sales"] - group["cost"]  # gross: sales - product cost
        if group.get("operating") is not None:
            group["net"] = group["profit"] - group["operating"]
    for p in products.values():
        packs = p["packs"]
        p["litres"] = p["pack_litres"] * packs
        p["selling_price"] = _money(p["sales"] / packs) if packs else None
        p["unit_cost"] = _money(p["cost_of_sold"] / packs) if packs else None
        p["profit_per_pack"] = p["selling_price"] - p["unit_cost"] if packs else None
        p["cost_per_litre"] = _money(p["cost_of_sold"] / p["litres"]) if p["litres"] else None
        p["price_per_litre"] = _money(p["sales"] / p["litres"]) if p["litres"] else None
        p["profit_per_litre"] = (p["price_per_litre"] - p["cost_per_litre"]
                                 if p["litres"] else None)
        p["categories"] = OrderedDict((k, _money(v)) for k, v in p["categories"].items())
        p["per_litre"] = OrderedDict((k, _money(v / p["litres"]) if p["litres"] else None)
                                     for k, v in p["sold_categories"].items())
        p["damage_loss"] = _money(p["cost"] - p["cost_of_sold"])
        p["explanation"] = explain(p)
        p["batch_codes"] = sorted(batches[b]["batch_code"] for b in p["batches"] if batches[b])
    sales = sum((p["sales"] for p in products.values()), ZERO)
    cost = sum((p["cost"] for p in products.values()), ZERO)
    gross = sales - cost
    total = gross - operating["total"]
    shown = OrderedDict((k, v) for k, v in CATEGORIES.items() if k not in OLDER
                        or any(b and b["totals"][k] > 0 for b in batches.values()))
    breakdown = OrderedDict((k, _money(v)) for k, v in breakdown.items() if k in shown)
    return {
        "packs": sum(p["packs"] for p in products.values()), "sales": sales, "cost": cost,
        "gross_profit": gross, "operating": operating,
        "expenses": cost + operating["total"], "profit": total,
        "margin_percent": _money(total / sales * 100) if sales else None,
        "statement": statement(breakdown, sales, cost, gross, operating, total),
        "products": list(products.values()), "days": list(reversed(days.values())),
        "weeks": list(reversed(weeks.values())),
        "months": list(reversed(months.values())), "cost_missing": missing,
        "breakdown": breakdown, "categories": shown,
        "batches": [b for b in batches.values() if b],
        **payments(manufacturer_id, period),
    }


def statement(breakdown, sales, cost, gross, operating, net):
    """The Profit & Loss statement, line by line: (label, amount, kind)."""
    lines = [("Total sales revenue", sales, "income")]
    lines += [(CATEGORIES[k][0] + (" cost" if k in ("raw", "buckets") else ""),
               v, "expense") for k, v in breakdown.items()
              if k in ("raw", "buckets") or v > 0]
    lines.append(("Gross profit (sales - product cost)", gross, "subtotal"))
    lines += [(operating_expenses.LABELS[k], v, "expense")
              for k, v in operating["amounts"].items()]
    lines.append(("Total expenses", cost + operating["total"], "total"))
    lines.append(("Net profit" if net >= 0 else "Net loss", net, "net"))
    return lines


def payments(manufacturer_id, period):
    """Payments and refunds of the period (invoices of orders delivered in it;
    refunds paid in it)."""
    row = query_one(
        "SELECT COALESCE(SUM(r.invoice_amount), 0) AS invoiced, "
        "COALESCE(SUM(r.amount_received), 0) AS received FROM receivables r "
        "WHERE r.manufacturer_id = %s AND r.delivered_at >= %s AND r.delivered_at < %s",
        (manufacturer_id, period.start_dt, period.end_dt))
    refunded = query_one(
        "SELECT COALESCE(SUM(f.amount), 0) AS n FROM refunds f "
        "JOIN return_requests r ON r.id = f.return_request_id "
        "WHERE r.supplier_id = %s AND r.flow = 'DEALER_TO_MANUFACTURER' AND f.status = 'PAID' "
        "AND COALESCE(f.refund_date, f.updated_at) >= %s "
        "AND COALESCE(f.refund_date, f.updated_at) < %s",
        (manufacturer_id, period.start_dt, period.end_dt))["n"]
    received = Decimal(row["received"])
    return {"received": received, "pending": Decimal(row["invoiced"]) - received,
            "refunds": Decimal(refunded)}


# --- Page and PDF ---------------------------------------------------------------------------
def report(figures, period, user):
    """The figures as a Reports-style report, for the PDF."""
    def m(v):
        return fmt_money(v) if v is not None else "-"
    kpis = [
        kpi("Products sold to dealers", f"{figures['packs']:,} packs", "box-seam"),
        kpi("Total sales revenue", m(figures["sales"]), "cash-stack"),
        kpi("Total expenses", m(figures["expenses"]), "gear"),
        kpi("Net profit" if figures["profit"] >= 0 else "Net loss", m(figures["profit"]),
            "graph-up-arrow",
            f"{figures['margin_percent']}% margin" if figures["margin_percent"] is not None
            else None),
        kpi("Pending dealer payments", m(figures["pending"]), "hourglass-split"),
        kpi("Received payments", m(figures["received"]), "check2-circle"),
        kpi("Total refunds", m(figures["refunds"]), "arrow-return-left"),
    ]
    products = table("products", "Product-wise profit", [
        ("product_name", "Product", "text"), ("pack_size", "Size", "text"),
        ("packs", "Qty sold", "int"), ("cost_per_litre", "Cost / litre", "money"),
        ("unit_cost", "Cost / bucket", "money"), ("selling_price", "Price / bucket", "money"),
        ("profit_per_litre", "Profit / litre", "money"),
        ("profit_per_pack", "Profit / bucket", "money"), ("profit", "Gross profit", "money")],
        figures["products"])
    pl = table("statement", "Profit & Loss statement", [
        ("item", "Particulars", "text"), ("amount", "Amount", "money")],
        [{"item": label, "amount": amount} for label, amount, _ in figures["statement"]])
    opex = table("operating", "Operating expenses charged (monthly amounts)", [
        ("month", "Month", "text"), ("days", "Days charged", "text"),
        ("labour", "Labour", "money"), ("electricity", "Electricity", "money"),
        ("water", "Water", "money"), ("total", "Total", "money"), ("source", "Amounts", "text")],
        [dict({"month": o["label"], "total": o["total"], "source": o["source"],
               "days": "whole month" if o["whole"] else f"{o['days']} of {o['days_in_month']}"},
              **o["amounts"]) for o in figures["operating"]["months"]])
    breakdown = table("breakdown", "Product cost breakdown (packs sold)", [
        ("category", "Expense category", "text"), ("amount", "Amount", "money")],
        [{"category": CATEGORIES[k][0], "amount": v} for k, v in figures["breakdown"].items()]
        + [{"category": "Total product cost", "amount": figures["cost"]}])
    cat_cols = [(k, label, "money") for k, (label, _) in figures["categories"].items()]
    per_litre = table("per_litre", "Cost per litre by product", [
        ("product", "Product", "text")] + cat_cols + [("cost_per_litre", "Total / litre", "money"),
                                                     ("price_per_litre", "Price / litre", "money")],
        [dict({"product": f"{p['product_name']} {p['pack_size']}",
               "cost_per_litre": p["cost_per_litre"], "price_per_litre": p["price_per_litre"]},
              **p["per_litre"]) for p in figures["products"]])
    batch_rows = []
    for b in figures["batches"]:
        row = {"batch": b["batch_code"], "product": b["product_name"],
               "quantity": f"{b['quantity']:,} {b['unit']}", "total": _money(b["total"]),
               "per_unit": _money(b["total"] / b["quantity"]) if b["quantity"] else None}
        row.update({k: _money(v) if b["recorded"][k] else None for k, v in b["totals"].items()})
        batch_rows.append(row)
    batches = table("batches", "Batch cost breakdown (blank = not recorded)", [
        ("batch", "Batch", "text"), ("product", "Product", "text"), ("quantity", "Made", "text")]
        + cat_cols + [("total", "Total", "money"), ("per_unit", "Cost / litre", "money")],
        batch_rows)
    periodic = [("period", "Period", "text"), ("packs", "Packs sold", "int"),
                ("sales", "Sales", "money"), ("cost", "Product cost", "money"),
                ("profit", "Gross profit", "money")]
    net_cols = periodic + [("operating", "Operating expenses", "money"),
                           ("net", "Net profit", "money")]
    notes = ["Net profit = sales revenue - raw material cost - empty bucket cost - labour - "
             "electricity - water charges. Sales: delivered dealer orders, less returns and "
             "refunds. Raw material and bucket cost: of the packs sold (batch cost per litre x "
             "size + the bucket at the price saved when it was packed).",
             "Labour, electricity and water are monthly amounts: a whole month is charged "
             "once; part of a month is charged by its days (monthly amount x days / days in "
             "the month). Daily figures are before these expenses."]
    for p in figures["products"]:
        if p["explanation"]:
            notes.append(f"{'LOSS' if p['explanation']['loss'] else 'PROFIT'} - "
                         f"{p['product_name']} {p['pack_size']}: {p['explanation']['text']}")
    if figures["cost_missing"]:
        notes.append(f"{figures['cost_missing']} order line(s) come from batches without a "
                     "recorded cost; their cost is counted as 0.")
    return {"title": "Manufacturer Profit & Loss",
            "subtitle": user.company_name or user.full_name,
            "period": period, "generated_at": datetime.now(),
            "sections": [section("profit", "Profit & Loss", "graph-up-arrow", kpis=kpis,
                                 tables=[pl, opex, breakdown, products, per_litre, batches,
                                         table("monthly", "Monthly profit & loss", net_cols,
                                               figures["months"]),
                                         table("weekly", "Weekly profit & loss (weeks "
                                               "from Monday)", net_cols,
                                               [dict(w, period=f"{w['from']:%d %b} - "
                                                     f"{w['to']:%d %b %Y}")
                                                for w in figures["weeks"]]),
                                         table("daily", "Daily gross profit", periodic,
                                               figures["days"])],
                                 notes=notes)]}


@manufacturer_profit_bp.route("/manufacturer/profit")
@role_required(ROLE_MANUFACTURER)
def index():
    period = parse_period(request.args)
    figures = profit(current_user.id, period)
    return render_template("reports/manufacturer_profit.html", figures=figures, period=period,
                           periods=PERIODS)


@manufacturer_profit_bp.route("/manufacturer/profit/pdf")
@role_required(ROLE_MANUFACTURER)
def pdf():
    period = parse_period(request.args)
    data = report(profit(current_user.id, period), period, current_user)
    span = (f"all-time-to-{period.end:%Y%m%d}" if period.key == "all"
            else f"{period.start:%Y%m%d}-{period.end:%Y%m%d}")
    return Response(report_export.to_pdf(data, current_user), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             f'attachment; filename="coatwise-manufacturer-profit-{span}.pdf"'})


@manufacturer_profit_bp.route("/manufacturer/profit/expenses", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def expenses():
    """Moved to Manufacturer -> Operating Expenses."""
    return redirect(url_for("operating_expenses.labour"))

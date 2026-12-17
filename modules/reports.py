"""Phase 7 - Reports & Analytics.

Every figure is calculated from the records CoatWise already keeps in MySQL
(production batches, raw materials and their movements, quality tests,
finished goods, orders, dispatches and distributor stock). Nothing is stored
or entered by hand for analytics, so the reports follow new records at once.

A report is a plain structure, shared by the page, the JSON API and the
PDF / Excel exports:

    {"title", "subtitle", "period", "sections": [
        {"id", "title", "icon", "notes": [...], "kpis": [...],
         "charts": [...], "tables": [...]}]}

Rules that keep the figures honest:
  * Quantities in different units are never added together: kg and L (and
    pcs) are totalled separately, after converting g -> kg and ml -> L.
  * Each order is counted once, in exactly one status group (pending,
    accepted, dispatched, delivered, rejected, cancelled), on the date it was
    placed. Order value excludes rejected and cancelled orders.
  * Each dispatch is counted once, on the date it was created.
  * Stock levels are the current stock (a snapshot); stock movements follow
    the selected date range.
Scope: a manufacturer, distributor or dealer only ever sees records in which
it is a party; the Admin sees everything, read-only.
"""
import calendar
from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from database.db import query_all, query_one
from modules.catalog_common import BASE_UNIT, convert, dimension, fmt_money, fmt_quantity
from modules.orders import DISPATCH_LABELS, STATUS_LABELS
from modules.role_management import (
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
)

TABLE_LIMIT = 1000     # rows of one table on the page (the export holds more)
EXPORT_LIMIT = 50000   # rows of one table in an export
LOW_STOCK_PACKS = 5    # distributor stock: a pack size with this many free packs or fewer

# --- Date ranges ----------------------------------------------------------------------------
PERIODS = OrderedDict([
    ("today", "Today"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("this_month", "This month"),
    ("prev_month", "Previous month"),
    ("this_year", "This year"),
    ("all", "All time"),
    ("custom", "Custom range"),
])
DEFAULT_PERIOD = "this_year"
EARLIEST = date(2000, 1, 1)
MAX_RANGE_DAYS = 366 * 20


class Period:
    """A date range, both ends included."""

    def __init__(self, key, start, end, error=None):
        self.key, self.start, self.end, self.error = key, start, end, error

    @property
    def label(self):
        return PERIODS[self.key]

    @property
    def start_dt(self):
        return datetime.combine(self.start, time.min)

    @property
    def end_dt(self):  # exclusive
        return datetime.combine(self.end + timedelta(days=1), time.min)

    @property
    def text(self):
        if self.key == "all":
            return f"All time (up to {self.end:%d %b %Y})"
        if self.start == self.end:
            return f"{self.start:%d %b %Y}"
        return f"{self.start:%d %b %Y} to {self.end:%d %b %Y}"

    def args(self):
        """Query-string values that select this range again."""
        if self.key == "custom":
            return {"period": "custom", "from": self.start.isoformat(),
                    "to": self.end.isoformat()}
        return {"period": self.key}

    def as_dict(self):
        return {"key": self.key, "label": self.label, "start": self.start.isoformat(),
                "end": self.end.isoformat(), "text": self.text}


def _parse_date(value):
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def parse_period(args, today=None):
    """The range chosen with ?period=...&from=YYYY-MM-DD&to=YYYY-MM-DD."""
    today = today or date.today()
    key = args.get("period") or DEFAULT_PERIOD
    error = None
    if key not in PERIODS:
        key, error = DEFAULT_PERIOD, "Unknown date range; showing this year."
    if key == "custom":
        start, end = _parse_date(args.get("from")), _parse_date(args.get("to"))
        if start is None or end is None:
            error = "Enter both a start date and an end date for a custom range."
        elif start > end:
            error = "The start date must be on or before the end date."
        elif start < EARLIEST or (end - start).days > MAX_RANGE_DAYS:
            error = "That date range is too long."
        else:
            return Period(key, start, end)
        key = DEFAULT_PERIOD
    if key == "today":
        start = today
    elif key == "7d":
        start = today - timedelta(days=6)
    elif key == "30d":
        start = today - timedelta(days=29)
    elif key == "this_month":
        start = today.replace(day=1)
    elif key == "prev_month":
        end = today.replace(day=1) - timedelta(days=1)
        return Period(key, end.replace(day=1), end, error)
    elif key == "this_year":
        start = today.replace(month=1, day=1)
    else:  # all
        start = EARLIEST
    return Period(key, start, today, error)


# --- Trends: day / week / month / year buckets -----------------------------------------------
GRAINS = OrderedDict([("day", "Daily"), ("week", "Weekly"), ("month", "Monthly"),
                      ("year", "Yearly")])
BUCKET_NAMES = {"day": "Day", "week": "Week", "month": "Month", "year": "Year"}


def _bucket(day, grain):
    if grain == "day":
        return day
    if grain == "week":
        return day - timedelta(days=day.weekday())
    if grain == "month":
        return day.replace(day=1)
    return date(day.year, 1, 1)


def _next(bucket, grain):
    if grain == "day":
        return bucket + timedelta(days=1)
    if grain == "week":
        return bucket + timedelta(days=7)
    if grain == "month":
        days = calendar.monthrange(bucket.year, bucket.month)[1]
        return bucket + timedelta(days=days)
    return date(bucket.year + 1, 1, 1)


def _bucket_label(bucket, grain, many_years):
    if grain == "day":
        return f"{bucket:%d %b %Y}" if many_years else f"{bucket:%d %b}"
    if grain == "week":
        return f"Week of {bucket:%d %b %Y}" if many_years else f"Week of {bucket:%d %b}"
    if grain == "month":
        return f"{bucket:%b %Y}"
    return str(bucket.year)


def default_grain(start, end):
    days = (end - start).days + 1
    if days <= 31:
        return "day"
    if days <= 120:
        return "week"
    if days <= 1100:
        return "month"
    return "year"


def trend(points, period, series):
    """points: [(date, series_label, value)] -> chart data for every grain.

    ``series`` gives the dataset order. Buckets without records are shown as 0.
    For "All time" the range starts at the first record.
    """
    start, end = period.start, period.end
    if period.key == "all":
        start = min((p[0] for p in points), default=end)
    many_years = start.year != end.year
    span = (end - start).days + 1
    grains = OrderedDict()
    for grain in GRAINS:
        if (grain == "day" and span > 731) or (grain == "week" and span > 3660):
            continue
        keys, bucket = [], _bucket(start, grain)
        while bucket <= end:
            keys.append(bucket)
            bucket = _next(bucket, grain)
        index = {k: i for i, k in enumerate(keys)}
        data = {s: [0.0] * len(keys) for s in series}
        for day, label, value in points:
            i = index.get(_bucket(day, grain))
            if i is not None and label in data:
                data[label][i] += float(value or 0)
        grains[grain] = {
            "labels": [_bucket_label(k, grain, many_years) for k in keys],
            "datasets": [{"label": s, "data": [round(v, 3) for v in data[s]]} for s in series],
        }
    grain = default_grain(start, end)
    if grain not in grains:
        grain = next(iter(grains))
    return grains, grain


# --- Building blocks ------------------------------------------------------------------------
def number(value):
    return f"{int(value or 0):,}"


def pct(part, whole):
    return f"{(Decimal(part) * 100 / Decimal(whole)):.1f}%" if whole else "0.0%"


def qty_text(totals):
    """[('kg', 35), ('L', 60)] -> '35 kg + 60 L' (thousands separated)."""
    if not totals:
        return "0"
    parts = []
    for unit, value in totals:
        text = fmt_quantity(value)
        whole, _, frac = text.partition(".")
        parts.append(f"{int(whole):,}{'.' + frac if frac else ''} {unit}")
    return " + ".join(parts)


def base_totals(rows, qty="qty", unit="unit"):
    """Sum quantities per dimension in base units: [('kg', ...), ('L', ...)]."""
    totals = {}
    for row in rows:
        if row[qty] is None:
            continue
        base = BASE_UNIT[dimension(row[unit])]
        totals[base] = totals.get(base, Decimal("0")) + convert(row[qty], row[unit], base)
    return [(u, totals[u]) for u in ("kg", "L", "pcs") if u in totals]


def kpi(label, value, icon, note=None, tone="", raw=None):
    return {"label": label, "value": value, "icon": icon, "note": note, "tone": tone,
            "raw": float(raw) if isinstance(raw, Decimal) else raw}


def chart(cid, title, kind, labels=None, datasets=None, money=False, empty="No data.",
          grains=None, grain=None, stacked=False, unit=None):
    datasets = datasets or []
    if grains:
        has_data = any(any(d["data"]) for g in grains.values() for d in g["datasets"])
    else:
        has_data = any(any(float(v or 0) for v in d["data"]) for d in datasets)
    return {"id": cid, "title": title, "type": kind, "labels": labels or [],
            "datasets": [{"label": d["label"], "data": [float(v or 0) for v in d["data"]]}
                         for d in datasets],
            "money": money, "empty": empty, "grains": grains, "grain": grain,
            "stacked": stacked, "unit": unit, "has_data": has_data,
            "grain_labels": {g: GRAINS[g] for g in (grains or {})}}


def table(tid, title, columns, rows, truncated=False, totals=None, note=None,
          empty="No records in this period."):
    return {"id": tid, "title": title,
            "columns": [{"key": k, "label": label, "kind": kind} for k, label, kind in columns],
            "rows": [dict(r) for r in rows], "truncated": truncated, "totals": totals,
            "note": note, "empty": empty}


def section(sid, title, icon, kpis=(), charts=(), tables=(), notes=()):
    return {"id": sid, "title": title, "icon": icon, "kpis": list(kpis),
            "charts": list(charts), "tables": list(tables), "notes": list(notes)}


def _limited(sql, params, limit):
    rows = list(query_all(sql + " LIMIT %s", [*params, limit + 1]))
    return rows[:limit], len(rows) > limit


def _between(column, period):
    return f"{column} >= %s AND {column} < %s", [period.start_dt, period.end_dt]


def _scope(column, user_id):
    return (f" AND {column} = %s", [user_id]) if user_id is not None else ("", [])


def _top(rows, label_key, value_key, n=10):
    rows = sorted(rows, key=lambda r: r[value_key] or 0, reverse=True)[:n]
    return [r[label_key] for r in rows], [r[value_key] or 0 for r in rows]


def _sum(rows, key):
    return sum((r[key] or 0) for r in rows)


# --- Production ------------------------------------------------------------------------------
def production_section(period, limit, manufacturer_id=None):
    when, params = _between("b.completed_at", period)
    scope, sp = _scope("b.manufacturer_id", manufacturer_id)
    where = f"b.status = 'COMPLETED' AND {when}{scope}"
    params = params + sp
    by_unit = query_all(f"SELECT b.unit, SUM(b.actual_quantity) AS qty, COUNT(*) AS n "
                        f"FROM production_batches b WHERE {where} GROUP BY b.unit", params)
    completed = sum(r["n"] for r in by_unit)
    produced = base_totals(by_unit)
    open_scope, op = _scope("manufacturer_id", manufacturer_id)
    ongoing = query_one("SELECT COUNT(*) AS n FROM production_batches "
                        f"WHERE status = 'IN_PROGRESS'{open_scope}", op)["n"]
    planned = query_one("SELECT COUNT(*) AS n FROM production_batches "
                        f"WHERE status IN ('DRAFT', 'PLANNED'){open_scope}", op)["n"]

    daily = query_all(f"SELECT DATE(b.completed_at) AS day, b.unit, SUM(b.actual_quantity) AS qty, "
                      f"COUNT(*) AS n FROM production_batches b WHERE {where} "
                      f"GROUP BY DATE(b.completed_at), b.unit", params)
    points, series = [], []
    for r in daily:
        base = BASE_UNIT[dimension(r["unit"])]
        label = f"Produced ({base})"
        if label not in series:
            series.append(label)
        points.append((r["day"], label, convert(r["qty"] or 0, r["unit"], base)))
    series.sort(key=lambda s: ("(kg)" not in s, s))
    grains, grain = trend(points, period, series)
    batch_points = [(r["day"], "Completed batches", r["n"]) for r in daily]
    batch_grains, _ = trend(batch_points, period, ["Completed batches"])

    products = query_all(
        "SELECT p.product_name, p.product_code, b.unit, COUNT(*) AS batches, "
        "SUM(b.actual_quantity) AS qty FROM production_batches b "
        f"JOIN products p ON p.id = b.product_id WHERE {where} "
        "GROUP BY p.id, p.product_name, p.product_code, b.unit ORDER BY qty DESC", params)
    for r in products:
        r["label"] = f"{r['product_name']} ({r['unit']})"
    labels, values = _top(products, "label", "qty")

    who = ", u.company_name AS manufacturer" if manufacturer_id is None else ""
    join = " JOIN users u ON u.id = b.manufacturer_id" if manufacturer_id is None else ""
    batches, truncated = _limited(
        f"SELECT b.batch_code, p.product_name, b.planned_quantity, b.actual_quantity, b.unit, "
        f"b.started_at, b.completed_at{who} FROM production_batches b "
        f"JOIN products p ON p.id = b.product_id{join} WHERE {where} "
        "ORDER BY b.completed_at DESC, b.id DESC", params, limit)
    batch_columns = [("batch_code", "Batch", "text"), ("product_name", "Product", "text")]
    if manufacturer_id is None:
        batch_columns.append(("manufacturer", "Manufacturer", "text"))
    batch_columns += [("planned_quantity", "Planned", "qty"), ("actual_quantity", "Produced", "qty"),
                      ("unit", "Unit", "text"), ("started_at", "Started", "datetime"),
                      ("completed_at", "Completed", "datetime")]

    trend_rows = []
    for i, label in enumerate(batch_grains[grain]["labels"]):
        row = {"bucket": label, "batches": int(batch_grains[grain]["datasets"][0]["data"][i])}
        for ds in grains.get(grain, {}).get("datasets", []):
            row[ds["label"]] = ds["data"][i]
        trend_rows.append(row)
    trend_columns = [("bucket", BUCKET_NAMES[grain], "text"),
                     ("batches", "Completed batches", "int")]
    trend_columns += [(s, s, "qty") for s in series]

    return section(
        "production", "Production Analytics", "gear-wide-connected",
        kpis=[
            kpi("Total Production", qty_text(produced), "boxes",
                "Quantity produced by completed batches", raw=None),
            kpi("Completed Batches", number(completed), "check2-square", "In this period",
                tone="approved", raw=completed),
            kpi("Products Produced", number(len({r["product_code"] for r in products})),
                "palette", "Different products", raw=len({r["product_code"] for r in products})),
            kpi("Ongoing Batches", number(ongoing), "hourglass-split",
                f"In progress now; {planned} draft or planned", raw=ongoing),
        ],
        charts=[
            chart("production-trend", "Production trend (quantity)", "bar", grains=grains, grain=grain,
                  empty="No batch was completed in this period."),
            chart("production-batches", "Completed batches", "bar", grains=batch_grains,
                  grain=grain, empty="No batch was completed in this period."),
            chart("production-products", "Product-wise production (top 10)", "hbar", labels,
                  [{"label": "Produced", "data": values}],
                  empty="No product was produced in this period."),
        ],
        tables=[
            table("production-by-period", f"{GRAINS[grain]} production", trend_columns,
                  trend_rows, totals={"bucket": "Total", "batches": completed,
                                      **{u: sum(r.get(u, 0) for r in trend_rows) for u in series}}),
            table("production-products", "Product-wise production",
                  [("product_name", "Product", "text"), ("product_code", "Code", "text"),
                   ("batches", "Batches", "int"), ("qty", "Produced", "qty"),
                   ("unit", "Unit", "text")], products,
                  totals={"product_name": "Total", "batches": completed}),
            table("production-batches", "Batch-wise production", batch_columns, batches,
                  truncated, totals={"batch_code": "Total", "unit": qty_text(produced)}),
        ],
        notes=["Production is counted when a batch is completed, on its completion date."],
    )


# --- Raw materials ---------------------------------------------------------------------------
RECEIPT_TYPES = ("PURCHASE", "OPENING", "ADJUSTMENT_IN", "STOCK_EDIT")
MOVEMENT_LABELS = {
    "OPENING": "Opening stock", "STOCK_EDIT": "Stock edited", "ADJUSTMENT_IN": "Stock added",
    "ADJUSTMENT_OUT": "Stock removed", "PRODUCTION_CONSUMPTION": "Used in production",
    "PRODUCTION_OUTPUT": "Produced", "RESERVATION": "Reserved for an order",
    "RESERVATION_RELEASE": "Reservation released", "DISPATCH": "Dispatched",
    "RECEIPT": "Received", "PURCHASE": "Purchase",
}


def raw_material_section(period, limit, manufacturer_id):
    scope, sp = _scope("m.manufacturer_id", manufacturer_id)
    counts = query_one("SELECT COUNT(*) AS total, SUM(m.status = 'ACTIVE') AS active, "
                       "SUM(m.status = 'ACTIVE' AND m.minimum_stock > 0 AND "
                       "m.current_stock <= m.minimum_stock) AS low FROM raw_materials m "
                       f"WHERE 1 = 1{scope}", sp)
    stock = query_all("SELECT m.unit, SUM(m.current_stock) AS qty, "
                      "SUM(m.current_stock * m.unit_price) AS value FROM raw_materials m "
                      f"WHERE m.status = 'ACTIVE'{scope} GROUP BY m.unit", sp)
    when, wp = _between("c.deducted_at", period)
    cscope, cp = _scope("c.manufacturer_id", manufacturer_id)
    consumption = query_all(
        "SELECT m.material_name, m.material_code, c.unit, SUM(c.actual_quantity) AS qty, "
        "SUM(c.material_cost) AS cost, COUNT(DISTINCT c.batch_id) AS batches "
        "FROM production_consumption c JOIN raw_materials m ON m.id = c.raw_material_id "
        f"WHERE c.deducted_at IS NOT NULL AND {when}{cscope} "
        "GROUP BY m.id, m.material_name, m.material_code, c.unit ORDER BY cost DESC",
        wp + cp)
    used = base_totals(consumption)
    used_cost = _sum(consumption, "cost")
    labels, values = _top(consumption, "material_name", "cost")

    tscope, tp = _scope("t.manufacturer_id", manufacturer_id)
    twhen, twp = _between("t.created_at", period)
    receipts = query_all(
        "SELECT t.unit, SUM(t.quantity_change) AS qty FROM inventory_transactions t "
        f"WHERE t.item_type = 'RAW_MATERIAL' AND t.quantity_change > 0 AND {twhen}{tscope} "
        f"AND t.movement_type IN ({', '.join(['%s'] * len(RECEIPT_TYPES))}) GROUP BY t.unit",
        twp + tp + list(RECEIPT_TYPES))
    received = base_totals(receipts)

    low = query_all(
        "SELECT m.material_code, m.material_name, m.current_stock, m.minimum_stock, m.unit, "
        "m.supplier_name FROM raw_materials m WHERE m.status = 'ACTIVE' AND m.minimum_stock > 0 "
        f"AND m.current_stock <= m.minimum_stock{scope} "
        "ORDER BY (m.current_stock / m.minimum_stock), m.material_name", sp)
    movements, truncated = _limited(
        "SELECT t.created_at, m.material_name, t.movement_type, t.quantity_change, "
        "t.balance_after, t.unit, t.reason FROM inventory_transactions t "
        "JOIN raw_materials m ON m.id = t.raw_material_id "
        f"WHERE t.item_type = 'RAW_MATERIAL' AND {twhen}{tscope} "
        "ORDER BY t.created_at DESC, t.id DESC", twp + tp, limit)
    for r in movements:
        r["movement"] = MOVEMENT_LABELS.get(r["movement_type"], r["movement_type"])
    stock_value = _sum(stock, "value")

    return section(
        "raw-materials", "Raw Material Analytics", "droplet-half",
        kpis=[
            kpi("Total Raw Materials", number(counts["total"]), "droplet-half",
                f"{int(counts['active'] or 0)} active", raw=counts["total"]),
            kpi("Available Stock", qty_text(base_totals(stock)), "box-seam",
                f"Active materials, worth {fmt_money(stock_value)}"),
            kpi("Material Consumption", qty_text(used), "fire",
                f"Used by production, cost {fmt_money(used_cost)}", raw=None),
            kpi("Stock Received", qty_text(received), "box-arrow-in-down",
                "Purchases, opening stock and stock added"),
            kpi("Low-stock Materials", number(counts["low"]), "exclamation-triangle",
                "At or below minimum level", tone="pending" if counts["low"] else "",
                raw=int(counts["low"] or 0)),
        ],
        charts=[
            chart("material-consumption", "Material-wise consumption cost (top 10)", "hbar",
                  labels, [{"label": "Consumption cost", "data": values}], money=True,
                  empty="No raw material was used by production in this period."),
        ],
        tables=[
            table("material-consumption", "Material-wise consumption",
                  [("material_name", "Material", "text"), ("material_code", "Code", "text"),
                   ("batches", "Batches", "int"), ("qty", "Quantity used", "qty"),
                   ("unit", "Unit", "text"), ("cost", "Cost", "money")], consumption,
                  totals={"material_name": "Total", "unit": qty_text(used), "cost": used_cost}),
            table("material-low-stock", "Low-stock materials",
                  [("material_name", "Material", "text"), ("material_code", "Code", "text"),
                   ("current_stock", "Current stock", "qty"),
                   ("minimum_stock", "Minimum level", "qty"), ("unit", "Unit", "text"),
                   ("supplier_name", "Supplier", "text")], low,
                  empty="No material is at or below its minimum level."),
            table("material-movements", "Raw material purchase and movement history",
                  [("created_at", "Date", "datetime"), ("material_name", "Material", "text"),
                   ("movement", "Movement", "text"), ("quantity_change", "Change", "qty"),
                   ("balance_after", "Balance", "qty"), ("unit", "Unit", "text"),
                   ("reason", "Reason", "text")], movements, truncated),
        ],
        notes=["CoatWise has no purchasing module: stock received is the opening stock and "
               "the stock added to materials (with its reason) in this period.",
               "Available stock and low-stock materials are current levels."],
    )


# --- Quality control -------------------------------------------------------------------------
def quality_section(period, limit, manufacturer_id=None):
    when, params = _between("q.submitted_at", period)
    scope, sp = _scope("q.manufacturer_id", manufacturer_id)
    where = f"q.status IN ('PASSED', 'FAILED') AND {when}{scope}"
    params = params + sp
    row = query_one("SELECT COUNT(*) AS tested, SUM(q.status = 'PASSED') AS passed, "
                    f"SUM(q.status = 'FAILED') AS failed FROM quality_tests q WHERE {where}",
                    params)
    tested, passed, failed = int(row["tested"]), int(row["passed"] or 0), int(row["failed"] or 0)
    open_scope, op = _scope("manufacturer_id", manufacturer_id)
    testing = query_one("SELECT COUNT(*) AS n FROM quality_tests WHERE status = 'IN_PROGRESS'"
                        f"{open_scope}", op)["n"]
    daily = query_all(f"SELECT DATE(q.submitted_at) AS day, q.status, COUNT(*) AS n "
                      f"FROM quality_tests q WHERE {where} GROUP BY DATE(q.submitted_at), q.status",
                      params)
    names = {"PASSED": "Approved", "FAILED": "Rejected"}
    grains, grain = trend([(r["day"], names[r["status"]], r["n"]) for r in daily], period,
                          ["Approved", "Rejected"])
    who = ", u.company_name AS manufacturer" if manufacturer_id is None else ""
    join = " JOIN users u ON u.id = q.manufacturer_id" if manufacturer_id is None else ""
    history, truncated = _limited(
        f"SELECT q.test_code, b.batch_code, p.product_name, q.status, q.test_date, "
        f"q.tested_by_name, q.submitted_at{who} FROM quality_tests q "
        f"JOIN production_batches b ON b.id = q.batch_id JOIN products p ON p.id = q.product_id"
        f"{join} WHERE {where} ORDER BY q.submitted_at DESC, q.id DESC", params, limit)
    for r in history:
        r["result"] = names[r["status"]]
    columns = [("test_code", "Test", "text"), ("batch_code", "Batch", "text"),
               ("product_name", "Product", "text")]
    if manufacturer_id is None:
        columns.append(("manufacturer", "Manufacturer", "text"))
    columns += [("result", "Result", "status"), ("test_date", "Test date", "date"),
                ("tested_by_name", "Tested by", "text"), ("submitted_at", "Decided", "datetime")]
    return section(
        "quality", "Quality Control Analytics", "clipboard2-check",
        kpis=[
            kpi("Batches Tested", number(tested), "clipboard2-check", "Test result recorded",
                raw=tested),
            kpi("Approved Batches", number(passed), "check-circle", "Passed quality testing",
                tone="approved", raw=passed),
            kpi("Rejected Batches", number(failed), "x-circle", "Failed quality testing",
                tone="rejected" if failed else "", raw=failed),
            kpi("Pass Rate", pct(passed, tested), "graph-up", "Of the batches tested",
                raw=float(round(Decimal(passed) * 100 / tested, 1)) if tested else 0.0),
            kpi("Failure Rate", pct(failed, tested), "graph-down", "Of the batches tested",
                raw=float(round(Decimal(failed) * 100 / tested, 1)) if tested else 0.0),
            kpi("Tests in Progress", number(testing), "hourglass-split", "Not decided yet",
                raw=testing),
        ],
        charts=[
            chart("quality-split", "Approved and rejected batches", "doughnut",
                  ["Approved", "Rejected"], [{"label": "Batches", "data": [passed, failed]}],
                  empty="No test result was recorded in this period."),
            chart("quality-trend", "Quality results over time", "bar", grains=grains,
                  grain=grain, stacked=True,
                  empty="No test result was recorded in this period."),
        ],
        tables=[table("quality-history", "Batch-wise quality history", columns, history,
                      truncated)],
        notes=["Each batch has one quality test; it is counted on the date its result was "
               "recorded."],
    )


# --- Orders ----------------------------------------------------------------------------------
ORDER_GROUPS = OrderedDict([
    ("Pending", ("PENDING",)),
    ("Accepted", ("ACCEPTED", "STOCK_RESERVED", "PROCESSING", "READY_FOR_DISPATCH")),
    ("Dispatched", ("DISPATCHED", "IN_TRANSIT")),
    ("Delivered", ("DELIVERED",)),
    ("Rejected", ("REJECTED",)),
    ("Cancelled", ("CANCELLED",)),
])
VALUE_SQL = ("COALESCE(SUM(CASE WHEN o.status NOT IN ('REJECTED', 'CANCELLED') "
             "THEN o.total_amount ELSE 0 END), 0)")


def _order_where(period, party=None, user_id=None, order_type=None):
    when, params = _between("o.created_at", period)
    where = when
    if party:
        where += f" AND o.{party}_id = %s"
        params.append(user_id)
    if order_type:
        where += " AND o.order_type = %s"
        params.append(order_type)
    return where, params


def order_summary(where, params):
    rows = query_all(f"SELECT o.status, COUNT(*) AS n, {VALUE_SQL} AS value FROM orders o "
                     f"WHERE {where} GROUP BY o.status", params)
    by_status = {r["status"]: r for r in rows}
    groups = OrderedDict((g, sum(by_status[s]["n"] for s in statuses if s in by_status))
                         for g, statuses in ORDER_GROUPS.items())
    return {"total": sum(r["n"] for r in rows), "value": _sum(rows, "value"),
            "groups": groups,
            "by_status": OrderedDict((s, by_status[s]["n"] if s in by_status else 0)
                                     for s in STATUS_LABELS)}


def order_kpis(summary, word="Orders", value_label="Total Order Value"):
    g = summary["groups"]
    return [
        kpi(f"Total {word}", number(summary["total"]), "receipt", "Placed in this period",
            raw=summary["total"]),
        kpi(value_label, fmt_money(summary["value"]), "currency-rupee",
            "Excluding rejected and cancelled orders", raw=summary["value"]),
        kpi("Pending", number(g["Pending"]), "hourglass-split", "Awaiting a decision",
            tone="pending" if g["Pending"] else "", raw=g["Pending"]),
        kpi("Accepted", number(g["Accepted"]), "check2-circle", "Accepted, being prepared",
            raw=g["Accepted"]),
        kpi("Dispatched", number(g["Dispatched"]), "truck", "Dispatched or in transit",
            raw=g["Dispatched"]),
        kpi("Delivered", number(g["Delivered"]), "box2-heart", "Completed", tone="approved",
            raw=g["Delivered"]),
        kpi("Rejected", number(g["Rejected"]), "x-circle", "Refused by the supplier",
            tone="rejected" if g["Rejected"] else "", raw=g["Rejected"]),
        kpi("Cancelled", number(g["Cancelled"]), "slash-circle", "Cancelled by the buyer",
            raw=g["Cancelled"]),
    ]


def order_status_chart(cid, summary, title="Order status distribution"):
    statuses = [s for s, n in summary["by_status"].items() if n]
    return chart(cid, title, "pie", [STATUS_LABELS[s] for s in statuses],
                 [{"label": "Orders", "data": [summary["by_status"][s] for s in statuses]}],
                 empty="No order was placed in this period.")


def order_trends(cid, title, where, params, period, value_series="Order value"):
    daily = query_all(f"SELECT DATE(o.created_at) AS day, COUNT(*) AS n, {VALUE_SQL} AS value "
                      f"FROM orders o WHERE {where} GROUP BY DATE(o.created_at)", params)
    count_grains, grain = trend([(r["day"], "Orders", r["n"]) for r in daily], period,
                                ["Orders"])
    value_grains, _ = trend([(r["day"], value_series, r["value"]) for r in daily], period,
                            [value_series])
    if grain not in count_grains:
        grain = next(iter(count_grains))
    return [
        chart(f"{cid}-count", f"{title}: number of orders", "bar", grains=count_grains,
              grain=grain, empty="No order was placed in this period."),
        chart(f"{cid}-value", f"{title}: value", "line", grains=value_grains, grain=grain,
              money=True, empty="No order was placed in this period."),
    ], count_grains, value_grains, grain


def monthly_order_table(tid, title, where, params):
    rows = query_all(
        f"SELECT DATE_FORMAT(o.created_at, '%%Y-%%m') AS month, COUNT(*) AS orders, "
        f"SUM(o.status = 'DELIVERED') AS delivered, "
        f"SUM(o.status IN ('REJECTED', 'CANCELLED')) AS closed, {VALUE_SQL} AS value "
        f"FROM orders o WHERE {where} GROUP BY month ORDER BY month", params)
    for r in rows:
        r["month_label"] = datetime.strptime(r["month"], "%Y-%m").strftime("%b %Y")
    return table(tid, title, [("month_label", "Month", "text"), ("orders", "Orders", "int"),
                              ("delivered", "Delivered", "int"),
                              ("closed", "Rejected or cancelled", "int"),
                              ("value", "Order value", "money")], rows,
                 totals={"month_label": "Total", "orders": _sum(rows, "orders"),
                         "delivered": _sum(rows, "delivered"), "closed": _sum(rows, "closed"),
                         "value": _sum(rows, "value")})


def order_products(where, params):
    return query_all(
        "SELECT i.product_name, i.product_code, i.pack_size, SUM(i.quantity) AS packs, "
        "SUM(i.line_total) AS value, COUNT(DISTINCT o.id) AS orders FROM order_items i "
        f"JOIN orders o ON o.id = i.order_id WHERE {where} "
        "AND o.status NOT IN ('REJECTED', 'CANCELLED') "
        "GROUP BY i.product_id, i.product_name, i.product_code, i.pack_size "
        "ORDER BY packs DESC, i.product_name", params)


def product_table(tid, title, rows, packs_label="Packs"):
    return table(tid, title, [("product_name", "Product", "text"),
                              ("product_code", "Code", "text"), ("pack_size", "Pack size", "text"),
                              ("orders", "Orders", "int"), ("packs", packs_label, "int"),
                              ("value", "Value", "money")], rows,
                 totals={"product_name": "Total", "packs": _sum(rows, "packs"),
                         "value": _sum(rows, "value")},
                 note="Rejected and cancelled orders are left out.")


def product_chart(cid, title, rows, series="Packs"):
    merged = OrderedDict()
    for r in rows:
        merged[r["product_name"]] = merged.get(r["product_name"], 0) + int(r["packs"] or 0)
    top = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)[:10]
    return chart(cid, title, "hbar", [k for k, _ in top],
                 [{"label": series, "data": [v for _, v in top]}],
                 empty="No product was ordered in this period.")


def party_rows(where, params, party):
    """Orders per buyer or supplier (``party`` = 'buyer' / 'supplier')."""
    return query_all(
        f"SELECT u.company_name, u.full_name, COUNT(*) AS orders, "
        f"SUM(o.status = 'DELIVERED') AS delivered, "
        f"SUM(o.status IN ('REJECTED', 'CANCELLED')) AS closed, {VALUE_SQL} AS value "
        f"FROM orders o JOIN users u ON u.id = o.{party}_id WHERE {where} "
        f"GROUP BY u.id, u.company_name, u.full_name ORDER BY value DESC, orders DESC", params)


def party_table(tid, title, rows, who):
    return table(tid, title, [("company_name", who, "text"), ("full_name", "Contact", "text"),
                              ("orders", "Orders", "int"), ("delivered", "Delivered", "int"),
                              ("closed", "Rejected or cancelled", "int"),
                              ("value", "Order value", "money")], rows,
                 totals={"company_name": "Total", "orders": _sum(rows, "orders"),
                         "delivered": _sum(rows, "delivered"), "closed": _sum(rows, "closed"),
                         "value": _sum(rows, "value")})


def order_list(tid, title, where, params, limit, show=("buyer", "supplier")):
    rows, truncated = _limited(
        "SELECT o.order_number, o.created_at, o.order_type, o.status, o.total_amount, "
        "b.company_name AS buyer, s.company_name AS supplier, "
        "(SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i WHERE i.order_id = o.id) "
        "AS packs, o.delivered_at FROM orders o JOIN users b ON b.id = o.buyer_id "
        f"JOIN users s ON s.id = o.supplier_id WHERE {where} "
        "ORDER BY o.created_at DESC, o.id DESC", params, limit)
    for r in rows:
        r["status_label"] = STATUS_LABELS[r["status"]]
    columns = [("order_number", "Order", "text"), ("created_at", "Placed", "datetime")]
    if "buyer" in show:
        columns.append(("buyer", "Buyer", "text"))
    if "supplier" in show:
        columns.append(("supplier", "Supplier", "text"))
    columns += [("status_label", "Status", "status"), ("packs", "Packs", "int"),
                ("total_amount", "Amount", "money"), ("delivered_at", "Delivered", "datetime")]
    return table(tid, title, columns, rows, truncated,
                 totals={"order_number": "Total", "packs": _sum(rows, "packs"),
                         "total_amount": _sum(rows, "total_amount")},
                 note="The total amount includes every order listed, also rejected and "
                      "cancelled ones." if rows else None)


# --- Finished goods (manufacturer) -----------------------------------------------------------
def finished_goods_section(period, limit, manufacturer_id):
    lots = query_all(
        "SELECT p.product_name, p.product_code, b.batch_code, g.pack_size, "
        "g.quantity_produced, g.quantity_available, g.quantity_reserved, g.quantity_dispatched, "
        "g.manufactured_at FROM finished_goods_inventory g "
        "JOIN products p ON p.id = g.product_id JOIN production_batches b ON b.id = g.batch_id "
        "WHERE g.manufacturer_id = %s ORDER BY g.manufactured_at DESC, g.id DESC",
        (manufacturer_id,))
    for r in lots:
        r["on_hand"] = r["quantity_available"] + r["quantity_reserved"]
    free, reserved = _sum(lots, "quantity_available"), _sum(lots, "quantity_reserved")
    products = OrderedDict()
    for r in lots:
        key = (r["product_name"], r["pack_size"])
        p = products.setdefault(key, {"product_name": r["product_name"],
                                      "product_code": r["product_code"],
                                      "pack_size": r["pack_size"], "lots": 0, "free": 0,
                                      "reserved": 0, "on_hand": 0, "dispatched": 0})
        p["lots"] += 1
        p["free"] += r["quantity_available"]
        p["reserved"] += r["quantity_reserved"]
        p["on_hand"] += r["on_hand"]
        p["dispatched"] += r["quantity_dispatched"]
    product_rows = sorted(products.values(), key=lambda p: (-p["on_hand"], p["product_name"]))
    top = [p for p in product_rows if p["on_hand"]][:10]
    when, wp = _between("t.created_at", period)
    movements, truncated = _limited(
        "SELECT t.created_at, p.product_name, b.batch_code, g.pack_size, t.movement_type, "
        "t.quantity_change, t.balance_after, t.reason FROM inventory_transactions t "
        "JOIN finished_goods_inventory g ON g.id = t.finished_good_id "
        "JOIN products p ON p.id = g.product_id JOIN production_batches b ON b.id = g.batch_id "
        f"WHERE t.item_type = 'FINISHED_GOOD' AND t.manufacturer_id = %s AND {when} "
        "ORDER BY t.created_at DESC, t.id DESC", [manufacturer_id] + wp, limit)
    for r in movements:
        r["movement"] = MOVEMENT_LABELS.get(r["movement_type"], r["movement_type"])
    return section(
        "inventory", "Inventory Analytics", "box-seam",
        kpis=[
            kpi("Total Available Stock", number(free + reserved), "box-seam",
                "Packs on hand (free + reserved)", raw=free + reserved),
            kpi("Reserved Stock", number(reserved), "lock", "Packs committed to orders",
                raw=reserved),
            kpi("Free Stock", number(free), "unlock", "Packs free to sell", tone="approved",
                raw=free),
            kpi("Stock Lots", number(len([r for r in lots if r["on_hand"]])), "boxes",
                "Batch and pack size lots with stock", raw=len([r for r in lots if r["on_hand"]])),
        ],
        charts=[chart("inventory-products", "Product-wise inventory (packs, top 10)", "hbar",
                      [f"{p['product_name']} {p['pack_size']}" for p in top],
                      [{"label": "Free", "data": [p["free"] for p in top]},
                       {"label": "Reserved", "data": [p["reserved"] for p in top]}],
                      stacked=True, empty="No finished goods in stock.")],
        tables=[
            table("inventory-products", "Product-wise inventory",
                  [("product_name", "Product", "text"), ("product_code", "Code", "text"),
                   ("pack_size", "Pack size", "text"), ("lots", "Lots", "int"),
                   ("free", "Free", "int"), ("reserved", "Reserved", "int"),
                   ("on_hand", "On hand", "int"), ("dispatched", "Dispatched", "int")],
                  product_rows, totals={"product_name": "Total", "free": free,
                                        "reserved": reserved, "on_hand": free + reserved,
                                        "dispatched": _sum(product_rows, "dispatched")},
                  empty="No finished goods yet."),
            table("inventory-batches", "Batch-wise inventory",
                  [("batch_code", "Batch", "text"), ("product_name", "Product", "text"),
                   ("pack_size", "Pack size", "text"), ("quantity_produced", "Produced", "int"),
                   ("quantity_available", "Free", "int"),
                   ("quantity_reserved", "Reserved", "int"),
                   ("quantity_dispatched", "Dispatched", "int"),
                   ("manufactured_at", "Manufactured", "datetime")], lots,
                  empty="No finished goods yet."),
            table("inventory-movements", "Stock movement history",
                  [("created_at", "Date", "datetime"), ("product_name", "Product", "text"),
                   ("batch_code", "Batch", "text"), ("pack_size", "Pack size", "text"),
                   ("movement", "Movement", "text"), ("quantity_change", "Change (packs)", "qty"),
                   ("balance_after", "Free after", "qty"), ("reason", "Reason", "text")],
                  movements, truncated),
        ],
        notes=["Stock figures are current levels, in packs; the movement history follows the "
               "selected dates."],
    )


# --- Dispatches ------------------------------------------------------------------------------
DISPATCH_GROUPS = OrderedDict([
    ("Pending", ("PENDING", "READY_FOR_DISPATCH")),
    ("Dispatched", ("DISPATCHED",)),
    ("In transit", ("IN_TRANSIT",)),
    ("Delivered", ("DELIVERED",)),
    ("Cancelled", ("CANCELLED",)),
])


def dispatch_summary(where, params):
    rows = query_all("SELECT d.status, COUNT(*) AS n FROM dispatches d "
                     f"JOIN orders o ON o.id = d.order_id WHERE {where} GROUP BY d.status",
                     params)
    by_status = {r["status"]: r["n"] for r in rows}
    groups = OrderedDict((g, sum(by_status.get(s, 0) for s in statuses))
                         for g, statuses in DISPATCH_GROUPS.items())
    perf = query_one(
        "SELECT COUNT(*) AS delivered, "
        "SUM(d.expected_delivery_date IS NOT NULL) AS with_date, "
        "SUM(d.expected_delivery_date IS NOT NULL AND DATE(d.delivered_at) <= "
        "d.expected_delivery_date) AS on_time, "
        "AVG(TIMESTAMPDIFF(HOUR, d.dispatched_at, d.delivered_at)) / 24 AS transit_days, "
        "AVG(TIMESTAMPDIFF(HOUR, o.created_at, d.dispatched_at)) / 24 AS lead_days "
        "FROM dispatches d JOIN orders o ON o.id = d.order_id "
        f"WHERE d.status = 'DELIVERED' AND {where}", params)
    return {"total": sum(by_status.values()), "groups": groups, "perf": perf}


def _days(value):
    return f"{Decimal(value):.1f} days" if value is not None else "-"


def dispatch_section(period, limit, supplier_id=None, sid="dispatch",
                     title="Dispatch Analytics"):
    when, params = _between("d.created_at", period)
    scope, sp = _scope("d.supplier_id", supplier_id)
    where, params = f"{when}{scope}", params + sp
    s = dispatch_summary(where, params)
    g, perf = s["groups"], s["perf"]
    rows, truncated = _limited(
        "SELECT d.dispatch_number, o.order_number, b.company_name AS buyer, "
        "sp.company_name AS supplier, d.status, d.transporter_name, d.dispatch_date, "
        "d.expected_delivery_date, d.delivered_at, d.created_at FROM dispatches d "
        "JOIN orders o ON o.id = d.order_id JOIN users b ON b.id = o.buyer_id "
        f"JOIN users sp ON sp.id = d.supplier_id WHERE {where} "
        "ORDER BY d.created_at DESC, d.id DESC", params, limit)
    for r in rows:
        r["status_label"] = DISPATCH_LABELS[r["status"]]
        r["on_time"] = ("" if r["status"] != "DELIVERED" or not r["expected_delivery_date"]
                        else "Yes" if r["delivered_at"].date() <= r["expected_delivery_date"]
                        else "Late")
    columns = [("dispatch_number", "Dispatch", "text"), ("order_number", "Order", "text")]
    if supplier_id is None:
        columns.append(("supplier", "Supplier", "text"))
    columns += [("buyer", "Customer", "text"), ("status_label", "Status", "status"),
                ("transporter_name", "Transporter", "text"),
                ("dispatch_date", "Dispatch date", "date"),
                ("expected_delivery_date", "Expected", "date"),
                ("delivered_at", "Delivered", "datetime"), ("on_time", "On time", "text")]
    delivered = int(perf["delivered"] or 0)
    with_date, on_time = int(perf["with_date"] or 0), int(perf["on_time"] or 0)
    return section(
        sid, title, "truck",
        kpis=[
            kpi("Total Dispatches", number(s["total"]), "truck", "Created in this period",
                raw=s["total"]),
            kpi("Pending Dispatches", number(g["Pending"]), "hourglass-split",
                "Being prepared or ready", tone="pending" if g["Pending"] else "",
                raw=g["Pending"]),
            kpi("Dispatched", number(g["Dispatched"]), "box-arrow-right", "Left the warehouse",
                raw=g["Dispatched"]),
            kpi("In Transit", number(g["In transit"]), "signpost-split", "On the way",
                raw=g["In transit"]),
            kpi("Delivered", number(g["Delivered"]), "box2-heart", "Completed deliveries",
                tone="approved", raw=g["Delivered"]),
            kpi("On-time Delivery", pct(on_time, with_date), "stopwatch",
                f"{on_time} of {with_date} with an expected date",
                raw=float(round(Decimal(on_time) * 100 / with_date, 1)) if with_date else 0.0),
            kpi("Average Transit Time", _days(perf["transit_days"]), "clock",
                "From dispatch to delivery"),
            kpi("Average Lead Time", _days(perf["lead_days"]), "calendar-check",
                "From order to dispatch"),
        ],
        charts=[chart(f"{sid}-status", "Delivery status analysis", "doughnut",
                      [k for k, v in g.items() if v],
                      [{"label": "Dispatches", "data": [v for v in g.values() if v]}],
                      empty="No dispatch was created in this period.")],
        tables=[table(f"{sid}-list", "Dispatches", columns, rows, truncated)],
        notes=[f"Delivery performance covers the {delivered} delivered dispatch"
               f"{'es' if delivered != 1 else ''} of this period."],
    )


# --- Distributor stock -----------------------------------------------------------------------
def distributor_stock_rows(distributor_id=None):
    scope, sp = _scope("s.distributor_id", distributor_id)
    return query_all(
        "SELECT u.company_name AS distributor, p.product_name, p.product_code, s.pack_size, "
        "SUM(s.quantity_received) AS received, SUM(s.quantity_available) AS free, "
        "SUM(s.quantity_reserved) AS reserved, SUM(s.quantity_dispatched) AS dispatched "
        "FROM distributor_stock s JOIN products p ON p.id = s.product_id "
        f"JOIN users u ON u.id = s.distributor_id WHERE 1 = 1{scope} "
        "GROUP BY s.distributor_id, u.company_name, s.product_id, p.product_name, "
        "p.product_code, s.pack_size ORDER BY u.company_name, p.product_name, s.pack_size", sp)


def distributor_inventory_section(period, limit, distributor_id):
    rows = distributor_stock_rows(distributor_id)
    for r in rows:
        r["on_hand"] = (r["free"] or 0) + (r["reserved"] or 0)
    free, reserved = _sum(rows, "free"), _sum(rows, "reserved")
    low = [r for r in rows if r["free"] <= LOW_STOCK_PACKS]
    top = sorted(rows, key=lambda r: r["on_hand"], reverse=True)[:10]
    when, wp = _between("m.created_at", period)
    movements, truncated = _limited(
        "SELECT m.created_at, p.product_name, s.pack_size, m.movement_type, m.quantity_change, "
        "m.balance_after, o.order_number, m.reason FROM distributor_stock_movements m "
        "JOIN distributor_stock s ON s.id = m.stock_id JOIN products p ON p.id = s.product_id "
        "LEFT JOIN orders o ON o.id = m.order_id "
        f"WHERE m.distributor_id = %s AND {when} ORDER BY m.created_at DESC, m.id DESC",
        [distributor_id] + wp, limit)
    for r in movements:
        r["movement"] = MOVEMENT_LABELS.get(r["movement_type"], r["movement_type"])
    stock_columns = [("product_name", "Product", "text"), ("product_code", "Code", "text"),
                     ("pack_size", "Pack size", "text"), ("received", "Received", "int"),
                     ("free", "Free", "int"), ("reserved", "Reserved", "int"),
                     ("on_hand", "On hand", "int"), ("dispatched", "Sold and dispatched", "int")]
    return section(
        "inventory", "Inventory Analytics", "box-seam",
        kpis=[
            kpi("Total Available Inventory", number(free + reserved), "box-seam",
                "Packs on hand (free + reserved)", raw=free + reserved),
            kpi("Reserved Inventory", number(reserved), "lock", "Packs committed to customers",
                raw=reserved),
            kpi("Free Inventory", number(free), "unlock", "Packs free to sell",
                tone="approved", raw=free),
            kpi("Low-stock Products", number(len(low)), "exclamation-triangle",
                f"{LOW_STOCK_PACKS} free packs or fewer", tone="pending" if low else "",
                raw=len(low)),
        ],
        charts=[chart("dstock-products", "Product-wise stock (packs, top 10)", "hbar",
                      [f"{r['product_name']} {r['pack_size']}" for r in top],
                      [{"label": "Free", "data": [r["free"] for r in top]},
                       {"label": "Reserved", "data": [r["reserved"] for r in top]}],
                      stacked=True, empty="No stock received yet.")],
        tables=[
            table("dstock-products", "Product-wise stock", stock_columns, rows,
                  totals={"product_name": "Total", "received": _sum(rows, "received"),
                          "free": free, "reserved": reserved, "on_hand": free + reserved,
                          "dispatched": _sum(rows, "dispatched")},
                  empty="No stock received yet."),
            table("dstock-low", "Low-stock products", stock_columns, low,
                  empty="No product is low on stock."),
            table("dstock-movements", "Stock movement history",
                  [("created_at", "Date", "datetime"), ("product_name", "Product", "text"),
                   ("pack_size", "Pack size", "text"), ("movement", "Movement", "text"),
                   ("quantity_change", "Change (packs)", "int"),
                   ("balance_after", "Free after", "int"), ("order_number", "Order", "text"),
                   ("reason", "Reason", "text")], movements, truncated),
        ],
        notes=["Stock figures are current levels, in packs; the movement history follows the "
               "selected dates.",
               f"A product and pack size is low on stock with {LOW_STOCK_PACKS} free packs or "
               "fewer."],
    )


# --- Role reports ----------------------------------------------------------------------------
def manufacturer_report(user_id, period, limit=TABLE_LIMIT):
    where, params = _order_where(period, "supplier", user_id)
    summary = order_summary(where, params)
    trend_charts, *_ = order_trends("orders-trend", "Order trend", where, params, period)
    products = order_products(where, params)
    orders = section(
        "orders", "Order Analytics", "receipt",
        kpis=order_kpis(summary, "Orders Received"),
        charts=[order_status_chart("orders-status", summary), *trend_charts,
                product_chart("orders-products", "Most ordered products (packs)", products)],
        tables=[monthly_order_table("orders-monthly", "Monthly order trends", where, params),
                party_table("orders-distributors", "Dealer-wise orders",
                            party_rows(where, params, "buyer"), "Dealer"),
                product_table("orders-products", "Product-wise orders", products),
                order_list("orders-list", "Orders received", where, params, limit,
                           show=("buyer",))],
        notes=["Orders are counted on the date they were placed, each in one status group."])
    return [
        production_section(period, limit, user_id),
        raw_material_section(period, limit, user_id),
        quality_section(period, limit, user_id),
        orders,
        finished_goods_section(period, limit, user_id),
        dispatch_section(period, limit, user_id),
    ]


def distributor_report(user_id, period, limit=TABLE_LIMIT):
    bought_where, bought_params = _order_where(period, "buyer", user_id)
    sold_where, sold_params = _order_where(period, "supplier", user_id)
    bought, sold = order_summary(bought_where, bought_params), order_summary(sold_where,
                                                                              sold_params)
    bought_products = order_products(bought_where, bought_params)
    sold_products = order_products(sold_where, sold_params)
    bought_charts, *_ = order_trends("purchases-trend", "Purchases", bought_where,
                                     bought_params, period, "Purchase value")
    sold_charts, *_ = order_trends("sales-trend", "Sales", sold_where, sold_params, period,
                                   "Sales value")
    purchases = section(
        "purchases", "Purchase Analytics", "bag",
        kpis=[kpi("Total Purchases", number(bought["total"]), "bag",
                  "Orders placed with manufacturers", raw=bought["total"]),
              kpi("Total Purchase Value", fmt_money(bought["value"]), "currency-rupee",
                  "Excluding rejected and cancelled orders", raw=bought["value"]),
              kpi("Packs Purchased", number(_sum(bought_products, "packs")), "boxes",
                  "On orders not rejected or cancelled", raw=_sum(bought_products, "packs"))],
        charts=[*bought_charts, product_chart("purchases-products",
                                              "Product-wise purchases (packs)", bought_products)],
        tables=[monthly_order_table("purchases-monthly", "Monthly purchases", bought_where,
                                    bought_params),
                product_table("purchases-products", "Product-wise purchases", bought_products),
                party_table("purchases-manufacturers", "Manufacturer-wise purchases",
                            party_rows(bought_where, bought_params, "supplier"),
                            "Manufacturer")])
    sales = section(
        "sales", "Sales Analytics", "graph-up-arrow",
        kpis=[kpi("Orders from Customers", number(sold["total"]), "receipt",
                  "Received in this period", raw=sold["total"]),
              kpi("Total Sales Value", fmt_money(sold["value"]), "currency-rupee",
                  "Excluding rejected and cancelled orders", raw=sold["value"]),
              kpi("Packs Sold", number(_sum(sold_products, "packs")), "boxes",
                  "On orders not rejected or cancelled", raw=_sum(sold_products, "packs"))],
        charts=[*sold_charts, product_chart("sales-products", "Product-wise sales (packs)",
                                            sold_products)],
        tables=[monthly_order_table("sales-monthly", "Monthly sales", sold_where, sold_params),
                product_table("sales-products", "Product-wise sales", sold_products),
                party_table("sales-dealers", "Customer-wise sales",
                            party_rows(sold_where, sold_params, "buyer"), "Customer")])
    orders = section(
        "orders", "Order Analytics", "receipt",
        kpis=[kpi("Orders Placed", number(bought["total"]), "bag",
                  "With manufacturers", raw=bought["total"]),
              kpi("Orders Received", number(sold["total"]), "receipt", "From customers",
                  raw=sold["total"]),
              *[kpi(label, number(bought["groups"][g] + sold["groups"][g]), icon,
                    f"{bought['groups'][g]} placed, {sold['groups'][g]} received",
                    tone=tone, raw=bought["groups"][g] + sold["groups"][g])
                for label, g, icon, tone in (
                    ("Pending Orders", "Pending", "hourglass-split", ""),
                    ("Accepted Orders", "Accepted", "check2-circle", ""),
                    ("Rejected Orders", "Rejected", "x-circle", ""),
                    ("Completed Orders", "Delivered", "box2-heart", "approved"))]],
        charts=[order_status_chart("orders-placed-status", bought,
                                   "Orders placed with manufacturers"),
                order_status_chart("orders-received-status", sold, "Orders received from customers")],
        tables=[order_list("orders-placed", "Orders placed with manufacturers", bought_where,
                           bought_params, limit, show=("supplier",)),
                order_list("orders-received", "Orders received from customers", sold_where,
                           sold_params, limit, show=("buyer",))],
        notes=["Orders are counted on the date they were placed, each in one status group. "
               "Completed orders are the delivered ones."])
    return [purchases, sales, distributor_inventory_section(period, limit, user_id), orders,
            delivery_section(period, limit, user_id)]


def delivery_section(period, limit, user_id):
    when, params = _between("d.created_at", period)
    incoming = dispatch_summary(f"{when} AND o.buyer_id = %s", params + [user_id])
    outgoing = dispatch_summary(f"{when} AND d.supplier_id = %s", params + [user_id])
    rows = []
    for name, s in (("Incoming deliveries (from manufacturers)", incoming),
                    ("Outgoing dispatches (to customers)", outgoing)):
        rows.append({"direction": name, "total": s["total"], **{
            k.lower().replace(" ", "_"): v for k, v in s["groups"].items()}})
    i, o = incoming["groups"], outgoing["groups"]
    detail, truncated = _limited(
        "SELECT d.dispatch_number, o.order_number, "
        "CASE WHEN d.supplier_id = %s THEN 'Outgoing' ELSE 'Incoming' END AS direction, "
        "CASE WHEN d.supplier_id = %s THEN b.company_name ELSE s.company_name END AS party, "
        "d.status, d.transporter_name, d.dispatch_date, d.expected_delivery_date, d.delivered_at "
        "FROM dispatches d JOIN orders o ON o.id = d.order_id "
        "JOIN users b ON b.id = o.buyer_id JOIN users s ON s.id = d.supplier_id "
        f"WHERE {when} AND (d.supplier_id = %s OR o.buyer_id = %s) "
        "ORDER BY d.created_at DESC, d.id DESC", [user_id, user_id] + params + [user_id, user_id],
        limit)
    for r in detail:
        r["status_label"] = DISPATCH_LABELS[r["status"]]
    in_transit = i["Dispatched"] + i["In transit"] + o["Dispatched"] + o["In transit"]
    return section(
        "deliveries", "Dispatch & Delivery Analytics", "truck",
        kpis=[
            kpi("Incoming Deliveries", number(incoming["total"]), "box-arrow-in-down",
                "Shipments from manufacturers", raw=incoming["total"]),
            kpi("Outgoing Dispatches", number(outgoing["total"]), "box-arrow-right",
                "Shipments to customers", raw=outgoing["total"]),
            kpi("Pending Deliveries", number(i["Pending"] + o["Pending"]), "hourglass-split",
                f"{i['Pending']} incoming, {o['Pending']} outgoing",
                raw=i["Pending"] + o["Pending"]),
            kpi("In-transit Deliveries", number(in_transit), "signpost-split",
                "Dispatched or in transit, both directions", raw=in_transit),
            kpi("Completed Deliveries", number(i["Delivered"] + o["Delivered"]), "box2-heart",
                f"{i['Delivered']} received, {o['Delivered']} delivered to customers",
                tone="approved", raw=i["Delivered"] + o["Delivered"]),
        ],
        charts=[chart("deliveries-split", "Deliveries by status", "bar",
                      list(DISPATCH_GROUPS),
                      [{"label": "Incoming", "data": list(i.values())},
                       {"label": "Outgoing", "data": list(o.values())}],
                      empty="No shipment was created in this period.")],
        tables=[table("deliveries-summary", "Deliveries by direction",
                      [("direction", "Direction", "text"), ("total", "Total", "int"),
                       ("pending", "Pending", "int"), ("dispatched", "Dispatched", "int"),
                       ("in_transit", "In transit", "int"), ("delivered", "Delivered", "int"),
                       ("cancelled", "Cancelled", "int")], rows),
                table("deliveries-list", "Shipments",
                      [("dispatch_number", "Dispatch", "text"), ("order_number", "Order", "text"),
                       ("direction", "Direction", "text"), ("party", "With", "text"),
                       ("status_label", "Status", "status"),
                       ("transporter_name", "Transporter", "text"),
                       ("dispatch_date", "Dispatch date", "date"),
                       ("expected_delivery_date", "Expected", "date"),
                       ("delivered_at", "Delivered", "datetime")], detail, truncated)],
        notes=["Shipments are counted on the date the dispatch was created."])


def dealer_report(user_id, period, limit=TABLE_LIMIT):
    where, params = _order_where(period, "buyer", user_id)
    summary = order_summary(where, params)
    products = order_products(where, params)
    charts, count_grains, value_grains, grain = order_trends(
        "purchases-trend", "Purchase trend", where, params, period, "Purchase value")
    purchases = section(
        "purchases", "Purchase Analytics", "bag",
        kpis=[kpi("Total Purchases", number(summary["total"]), "bag", "Orders placed",
                  raw=summary["total"]),
              kpi("Total Purchase Value", fmt_money(summary["value"]), "currency-rupee",
                  "Excluding rejected and cancelled orders", raw=summary["value"]),
              kpi("Packs Purchased", number(_sum(products, "packs")), "boxes",
                  "On orders not rejected or cancelled", raw=_sum(products, "packs"))],
        charts=[charts[1]],
        tables=[monthly_order_table("purchases-monthly", "Monthly purchases", where, params),
                product_table("purchases-products", "Product-wise purchases", products),
                party_table("purchases-distributors", "Dealer-wise purchases",
                            party_rows(where, params, "supplier"), "Dealer")])
    orders = section(
        "orders", "Order Analytics", "receipt",
        kpis=[k for k in order_kpis(summary, "Orders Placed", "Order Value")
              if k["label"] != "Order Value"],
        charts=[order_status_chart("orders-status", summary)],
        tables=[order_list("orders-list", "Orders placed", where, params, limit,
                           show=("supplier",))],
        notes=["Orders are counted on the date they were placed, each in one status group."])

    when, wp = _between("d.delivered_at", period)
    received, truncated = _limited(
        "SELECT d.delivered_at, o.order_number, u.company_name AS distributor, i.product_name, "
        "i.product_code, i.pack_size, di.quantity FROM dispatch_items di "
        "JOIN dispatches d ON d.id = di.dispatch_id JOIN order_items i ON i.id = di.order_item_id "
        "JOIN orders o ON o.id = d.order_id JOIN users u ON u.id = d.supplier_id "
        f"WHERE d.status = 'DELIVERED' AND o.buyer_id = %s AND {when} "
        "ORDER BY d.delivered_at DESC, di.id DESC", [user_id] + wp, limit)
    by_product = query_all(
        "SELECT i.product_name, i.product_code, i.pack_size, SUM(di.quantity) AS packs, "
        "COUNT(DISTINCT d.id) AS deliveries FROM dispatch_items di "
        "JOIN dispatches d ON d.id = di.dispatch_id JOIN order_items i ON i.id = di.order_item_id "
        "JOIN orders o ON o.id = d.order_id "
        f"WHERE d.status = 'DELIVERED' AND o.buyer_id = %s AND {when} "
        "GROUP BY i.product_id, i.product_name, i.product_code, i.pack_size "
        "ORDER BY packs DESC", [user_id] + wp)
    total_received = _sum(by_product, "packs")
    inventory = section(
        "inventory", "Inventory Analytics", "box-seam",
        kpis=[kpi("Total Received Stock", number(total_received), "box-arrow-in-down",
                  "Packs delivered to you", raw=total_received),
              kpi("Products Received", number(len({r["product_code"] for r in by_product})),
                  "palette", "Different products", raw=len({r["product_code"] for r in by_product})),
              kpi("Available Stock", "Not tracked", "box-seam",
                  "Needs the customer Inventory module"),
              kpi("Sold Stock", "Not tracked", "cart-check", "Needs customer sales tracking")],
        charts=[product_chart("inventory-products", "Product-wise stock received (packs)",
                              by_product)],
        tables=[table("inventory-products", "Product-wise stock received",
                      [("product_name", "Product", "text"), ("product_code", "Code", "text"),
                       ("pack_size", "Pack size", "text"), ("deliveries", "Deliveries", "int"),
                       ("packs", "Packs received", "int")], by_product,
                      totals={"product_name": "Total", "packs": total_received},
                      empty="Nothing was delivered to you in this period."),
                table("inventory-received", "Stock movement history (deliveries received)",
                      [("delivered_at", "Delivered", "datetime"), ("order_number", "Order", "text"),
                       ("distributor", "Dealer", "text"), ("product_name", "Product", "text"),
                       ("pack_size", "Pack size", "text"), ("quantity", "Packs", "int")],
                      received, truncated, empty="Nothing was delivered to you in this period.")],
        notes=["Received stock is counted from the deliveries recorded in CoatWise. Available "
               "and sold stock depend on the customer Inventory and sales modules, which are not "
               "built yet, so they are not shown rather than estimated."])
    top = products[:10]
    trends = section(
        "trends", "Purchase Trends", "graph-up",
        charts=[charts[0],
                chart("trends-value", "Purchase value trend", "area", grains=value_grains,
                      grain=grain, money=True, empty="No order was placed in this period."),
                product_chart("trends-products", "Most purchased products (packs)", products)],
        tables=[table("trends-products", "Most purchased products",
                      [("product_name", "Product", "text"), ("pack_size", "Pack size", "text"),
                       ("orders", "Orders", "int"), ("packs", "Packs", "int"),
                       ("value", "Value", "money")], top,
                      empty="No order was placed in this period.")],
        notes=["Use Daily, Weekly, Monthly and Yearly on a chart to change how it groups the "
               "purchases."])
    return [purchases, orders, inventory, trends]


def admin_report(period, limit=TABLE_LIMIT):
    users = query_all("SELECT role, COUNT(*) AS n, SUM(account_status = 'APPROVED') AS approved "
                      "FROM users GROUP BY role")
    by_role = {r["role"]: r for r in users}

    def count(role):
        return int(by_role[role]["n"]) if role in by_role else 0

    def approved(role):
        return int(by_role[role]["approved"] or 0) if role in by_role else 0

    production = production_section(period, limit)
    order_where, order_params = _order_where(period)
    orders = order_summary(order_where, order_params)
    dispatch = dispatch_section(period, limit, sid="dispatch", title="Dispatch Overview")
    completed = next(k for k in production["kpis"] if k["label"] == "Completed Batches")
    overview = section(
        "overview", "Business Overview", "speedometer2",
        kpis=[
            kpi("Manufacturers", number(count(ROLE_MANUFACTURER)), "buildings",
                f"{approved(ROLE_MANUFACTURER)} approved", raw=count(ROLE_MANUFACTURER)),
            kpi("Dealers", number(count(ROLE_DISTRIBUTOR)), "truck",
                f"{approved(ROLE_DISTRIBUTOR)} approved", raw=count(ROLE_DISTRIBUTOR)),
            kpi("Customers", number(count(ROLE_DEALER)), "shop",
                f"{approved(ROLE_DEALER)} approved", raw=count(ROLE_DEALER)),
            kpi("Registered Users", number(sum(int(r["n"]) for r in users)), "people",
                f"Including {count(ROLE_ADMIN)} administrator"
                f"{'s' if count(ROLE_ADMIN) != 1 else ''}", raw=sum(int(r["n"]) for r in users)),
            kpi("Total Production", production["kpis"][0]["value"], "boxes",
                f"{completed['value']} completed batches"),
            kpi("Total Orders", number(orders["total"]), "receipt",
                f"Worth {fmt_money(orders['value'])}", raw=orders["total"]),
            kpi("Total Dispatches", dispatch["kpis"][0]["value"], "truck",
                "Created in this period", raw=dispatch["kpis"][0]["raw"]),
        ],
        notes=["Account counts are all registered accounts today; the other figures follow the "
               "selected dates."])

    when, params = _between("b.completed_at", period)
    makers = query_all(
        "SELECT u.company_name, b.unit, COUNT(*) AS n, SUM(b.actual_quantity) AS qty "
        "FROM production_batches b JOIN users u ON u.id = b.manufacturer_id "
        f"WHERE b.status = 'COMPLETED' AND {when} GROUP BY u.id, u.company_name, b.unit", params)
    merged = OrderedDict()
    for r in makers:
        m = merged.setdefault(r["company_name"], {"company_name": r["company_name"],
                                                  "batches": 0, "lines": []})
        m["batches"] += r["n"]
        m["lines"].append(r)
    maker_rows = sorted(({"company_name": m["company_name"], "batches": m["batches"],
                          "produced": qty_text(base_totals(m["lines"]))}
                         for m in merged.values()), key=lambda m: -m["batches"])
    production["title"] = "Production Overview"
    production["charts"].insert(0, chart(
        "production-manufacturers", "Manufacturer-wise production (completed batches)", "hbar",
        [m["company_name"] for m in maker_rows[:10]],
        [{"label": "Completed batches", "data": [m["batches"] for m in maker_rows[:10]]}],
        empty="No batch was completed in this period."))
    production["tables"].insert(0, table(
        "production-manufacturers", "Manufacturer-wise production",
        [("company_name", "Manufacturer", "text"), ("batches", "Completed batches", "int"),
         ("produced", "Produced", "text")], maker_rows,
        totals={"company_name": "Total", "batches": _sum(maker_rows, "batches")}))
    quality = quality_section(period, limit)
    production["kpis"] += [k for k in quality["kpis"] if k["label"] in (
        "Approved Batches", "Rejected Batches", "Pass Rate")]
    production["charts"].append(quality["charts"][0])
    production["tables"].append(quality["tables"][0])

    trend_charts, *_ = order_trends("orders-trend", "Order trend", order_where, order_params,
                                    period)
    distributors = query_all(
        "SELECT u.company_name, u.full_name, "
        "SUM(o.buyer_id = u.id) AS placed, "
        "COALESCE(SUM(CASE WHEN o.buyer_id = u.id AND o.status NOT IN ('REJECTED', 'CANCELLED') "
        "THEN o.total_amount END), 0) AS placed_value, "
        "SUM(o.supplier_id = u.id) AS received, "
        "COALESCE(SUM(CASE WHEN o.supplier_id = u.id AND o.status NOT IN "
        "('REJECTED', 'CANCELLED') THEN o.total_amount END), 0) AS received_value "
        "FROM users u JOIN orders o ON (o.buyer_id = u.id OR o.supplier_id = u.id) "
        f"WHERE u.role = 'DISTRIBUTOR' AND {order_where} "
        "GROUP BY u.id, u.company_name, u.full_name ORDER BY placed_value + received_value DESC",
        order_params)
    sales = section(
        "orders", "Sales & Order Overview", "receipt",
        kpis=order_kpis(orders),
        charts=[order_status_chart("orders-status", orders), *trend_charts],
        tables=[
            monthly_order_table("orders-monthly", "Monthly order trends", order_where,
                                order_params),
            party_table("orders-manufacturers", "Manufacturer-wise orders (received)",
                        party_rows(f"{order_where} AND o.order_type = 'DISTRIBUTOR_PURCHASE'",
                                   order_params, "supplier"), "Manufacturer"),
            table("orders-distributors", "Dealer-wise orders",
                  [("company_name", "Dealer", "text"), ("full_name", "Contact", "text"),
                   ("placed", "Placed with manufacturers", "int"),
                   ("placed_value", "Purchase value", "money"),
                   ("received", "Received from customers", "int"),
                   ("received_value", "Sales value", "money")], distributors,
                  totals={"company_name": "Total", "placed": _sum(distributors, "placed"),
                          "placed_value": _sum(distributors, "placed_value"),
                          "received": _sum(distributors, "received"),
                          "received_value": _sum(distributors, "received_value")}),
            party_table("orders-dealers", "Customer-wise orders (placed)",
                        party_rows(f"{order_where} AND o.order_type = 'DEALER_PURCHASE'",
                                   order_params, "buyer"), "Customer"),
            order_list("orders-list", "All orders", order_where, order_params, limit),
        ],
        notes=["Orders are counted on the date they were placed, each in one status group. "
               "Values exclude rejected and cancelled orders."])
    return [overview, production, sales, admin_inventory_section(), dispatch]


def admin_inventory_section():
    makers = query_all(
        "SELECT u.company_name, COALESCE(SUM(g.quantity_available), 0) AS free, "
        "COALESCE(SUM(g.quantity_reserved), 0) AS reserved, "
        "(SELECT COUNT(*) FROM raw_materials m WHERE m.manufacturer_id = u.id AND "
        "m.status = 'ACTIVE' AND m.minimum_stock > 0 AND m.current_stock <= m.minimum_stock) "
        "AS low_materials FROM users u "
        "LEFT JOIN finished_goods_inventory g ON g.manufacturer_id = u.id "
        "WHERE u.role = 'MANUFACTURER' GROUP BY u.id, u.company_name ORDER BY u.company_name")
    for r in makers:
        r["on_hand"] = r["free"] + r["reserved"]
    stock = distributor_stock_rows()
    dist = OrderedDict()
    for r in stock:
        d = dist.setdefault(r["distributor"], {"company_name": r["distributor"], "free": 0,
                                               "reserved": 0, "low": 0})
        d["free"] += r["free"]
        d["reserved"] += r["reserved"]
        d["low"] += 1 if r["free"] <= LOW_STOCK_PACKS else 0
    dist_rows = list(dist.values())
    for r in dist_rows:
        r["on_hand"] = r["free"] + r["reserved"]
    low_materials = query_all(
        "SELECT u.company_name, m.material_name, m.material_code, m.current_stock, "
        "m.minimum_stock, m.unit FROM raw_materials m JOIN users u ON u.id = m.manufacturer_id "
        "WHERE m.status = 'ACTIVE' AND m.minimum_stock > 0 AND m.current_stock <= m.minimum_stock "
        "ORDER BY u.company_name, (m.current_stock / m.minimum_stock)")
    low_stock = [r for r in stock if r["free"] <= LOW_STOCK_PACKS]
    m_free, m_res = _sum(makers, "free"), _sum(makers, "reserved")
    d_free, d_res = _sum(dist_rows, "free"), _sum(dist_rows, "reserved")
    return section(
        "inventory", "Inventory Overview", "box-seam",
        kpis=[
            kpi("Manufacturer Inventory", number(m_free + m_res), "buildings",
                "Finished goods packs on hand", raw=m_free + m_res),
            kpi("Dealer Inventory", number(d_free + d_res), "truck",
                "Packs on hand", raw=d_free + d_res),
            kpi("Reserved Stock", number(m_res + d_res), "lock",
                f"{m_res} at manufacturers, {d_res} at dealers", raw=m_res + d_res),
            kpi("Available Stock", number(m_free + d_free), "unlock",
                "Free packs, manufacturers and dealers", tone="approved",
                raw=m_free + d_free),
            kpi("Low-stock Raw Materials", number(len(low_materials)), "exclamation-triangle",
                "At or below minimum level", tone="pending" if low_materials else "",
                raw=len(low_materials)),
            kpi("Low-stock Dealer Items", number(len(low_stock)), "exclamation-diamond",
                f"{LOW_STOCK_PACKS} free packs or fewer", raw=len(low_stock)),
        ],
        charts=[chart("inventory-split", "Stock on hand (packs)", "bar",
                      ["Manufacturers", "Dealers"],
                      [{"label": "Free", "data": [m_free, d_free]},
                       {"label": "Reserved", "data": [m_res, d_res]}], stacked=True,
                      empty="No stock on hand.")],
        tables=[
            table("inventory-manufacturers", "Manufacturer inventory",
                  [("company_name", "Manufacturer", "text"), ("free", "Free packs", "int"),
                   ("reserved", "Reserved packs", "int"), ("on_hand", "On hand", "int"),
                   ("low_materials", "Low-stock materials", "int")], makers,
                  totals={"company_name": "Total", "free": m_free, "reserved": m_res,
                          "on_hand": m_free + m_res,
                          "low_materials": _sum(makers, "low_materials")},
                  empty="No manufacturer yet."),
            table("inventory-distributors", "Dealer inventory",
                  [("company_name", "Dealer", "text"), ("free", "Free packs", "int"),
                   ("reserved", "Reserved packs", "int"), ("on_hand", "On hand", "int"),
                   ("low", "Low-stock items", "int")], dist_rows,
                  totals={"company_name": "Total", "free": d_free, "reserved": d_res,
                          "on_hand": d_free + d_res, "low": len(low_stock)},
                  empty="No dealer holds stock yet."),
            table("inventory-low-materials", "Low-stock raw materials",
                  [("company_name", "Manufacturer", "text"), ("material_name", "Material", "text"),
                   ("material_code", "Code", "text"), ("current_stock", "Current stock", "qty"),
                   ("minimum_stock", "Minimum level", "qty"), ("unit", "Unit", "text")],
                  low_materials, empty="No raw material is at or below its minimum level."),
            table("inventory-low-distributor", "Low-stock dealer items",
                  [("distributor", "Dealer", "text"), ("product_name", "Product", "text"),
                   ("pack_size", "Pack size", "text"), ("free", "Free", "int"),
                   ("reserved", "Reserved", "int")], low_stock,
                  empty="No dealer item is low on stock."),
        ],
        notes=["Inventory figures are current levels, in packs."])


TITLES = {
    ROLE_MANUFACTURER: "Manufacturer Reports & Analytics",
    ROLE_DISTRIBUTOR: "Dealer Reports & Analytics",
    ROLE_DEALER: "Customer Reports & Analytics",
    ROLE_ADMIN: "CoatWise Business Reports & Analytics",
}


def build_report(user, period, limit=TABLE_LIMIT):
    """The report for the signed-in ``user`` (only records it may see)."""
    if user.role == ROLE_MANUFACTURER:
        sections = manufacturer_report(user.id, period, limit)
    elif user.role == ROLE_DISTRIBUTOR:
        sections = distributor_report(user.id, period, limit)
    elif user.role == ROLE_DEALER:
        sections = dealer_report(user.id, period, limit)
    elif user.role == ROLE_ADMIN:
        sections = admin_report(period, limit)
    else:
        raise PermissionError(user.role)
    return {"title": TITLES[user.role],
            "subtitle": "All CoatWise accounts (read-only)" if user.role == ROLE_ADMIN
            else f"{user.company_name}",
            "period": period, "generated_at": datetime.now(), "sections": sections}

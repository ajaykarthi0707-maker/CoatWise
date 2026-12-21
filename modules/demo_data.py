"""Demo data: a complete, realistic paint business to explore CoatWise with.

    flask --app app seed-demo      add the demo accounts and their records
    flask --app app remove-demo    delete them again (nothing else is touched)

Everything belongs to three separate demo accounts, so existing accounts and
their records are never changed. The records are created through the REST
API, so they pass exactly the same validation as data entered by a user.
Only afterwards are the production dates moved into the past (spread over
the last four months), so that the dashboard charts and histories look like a
business that has been running for a while.

All companies, people, suppliers, recipes and figures are fictional.
"""
from datetime import date, timedelta
from decimal import Decimal

from flask import g
from werkzeug.security import generate_password_hash

from database.db import execute, query_all, query_one, transaction
from modules.role_management import role_label

DEMO_PASSWORD = "Demo@2026"
DEMO_USERS = {
    "MANUFACTURER": {
        "email": "demo.manufacturer@example.com", "full_name": "Kavya Menon",
        "company_name": "Indradhanush Coatings Pvt. Ltd. (Demo)", "phone": "+919000000001",
        "company_address": "Plot 14, MIDC Industrial Area, Chakan, Pune 410501"},
    "DISTRIBUTOR": {
        "email": "demo.distributor@example.com", "full_name": "Arjun Patil",
        "company_name": "Sahyadri Paint Dealers (Demo)", "phone": "+919000000002",
        "company_address": "22 Market Yard, Gultekdi, Pune 411037"},
    "DEALER": {
        "email": "demo.dealer@example.com", "full_name": "Fatima Shaikh",
        "company_name": "Shree Colour House (Demo)", "phone": "+919000000003",
        "company_address": "5 MG Road, Camp, Pune 411001"},
}

PRODUCTS = {
    "PIE": dict(product_name="Premium Interior Emulsion", product_code="IC-PIE-01",
                category="Interior Emulsion", paint_type="Water-based acrylic",
                description="Smooth matt finish for living rooms and bedrooms. Low odour.",
                packaging_sizes="1 L, 4 L, 10 L, 20 L", unit="L", base_price="285.00"),
    "EXT": dict(product_name="Exterior Weathercoat Emulsion", product_code="IC-EXT-01",
                category="Exterior Emulsion", paint_type="Water-based acrylic",
                description="Weather and algae resistant finish for exterior walls.",
                packaging_sizes="1 L, 4 L, 10 L, 20 L", unit="L", base_price="410.00"),
    "DIS": dict(product_name="Acrylic Distemper", product_code="IC-DIS-01",
                category="Distemper", paint_type="Water-based",
                description="Economical interior finish for new plaster.",
                packaging_sizes="1 kg, 5 kg, 10 kg, 20 kg", unit="kg", base_price="95.00"),
    "ENA": dict(product_name="Synthetic Enamel Gloss", product_code="IC-ENA-01",
                category="Enamel Paint", paint_type="Solvent-based alkyd",
                description="High-gloss enamel for wood and metal.",
                packaging_sizes="1 L, 4 L, 20 L", unit="L", base_price="360.00"),
    "PRI": dict(product_name="Interior Wall Primer", product_code="IC-PRI-01",
                category="Primer", paint_type="Water-based",
                description="Seals and evens out plaster before the top coat.",
                packaging_sizes="1 L, 4 L, 10 L, 20 L", unit="L", base_price="160.00"),
    "WPR": dict(product_name="Waterproof Roof Coat", product_code="IC-WPR-01",
                category="Waterproof Paint", paint_type="Elastomeric acrylic",
                description="Flexible, crack-bridging coating for terraces and roofs.",
                packaging_sizes="4 L, 10 L, 20 L", unit="L", base_price="520.00"),
}

# code: (name, category, unit, opening stock, minimum, price per unit, supplier)
MATERIALS = {
    "TIO2": ("Titanium Dioxide (Rutile)", "Pigment", "kg", 3000, 300, "310.00", "Konkan Pigments Ltd."),
    "CACO3": ("Calcium Carbonate", "Extender", "kg", 4000, 400, "12.50", "Deccan Minerals"),
    "TALC": ("Talc Powder", "Extender", "kg", 2000, 200, "18.00", "Deccan Minerals"),
    "OXRED": ("Iron Oxide Red", "Pigment", "kg", 150, 200, "140.00", "Konkan Pigments Ltd."),
    "BIND": ("Acrylic Binder", "Binder", "L", 4000, 400, "145.00", "Sahyadri Polymers"),
    "ALKYD": ("Alkyd Resin", "Binder", "L", 800, 100, "190.00", "Sahyadri Polymers"),
    "MTO": ("Mineral Turpentine", "Solvent", "L", 600, 80, "85.00", "Western Petrochem"),
    "H2O": ("Process Water", "Solvent", "L", 10000, 0, "0.50", "In-house RO plant"),
    "HEC": ("HEC Thickener", "Additive", "kg", 60, 10, "650.00", "Nova Additives"),
    "DISP": ("Dispersing Agent", "Additive", "L", 80, 10, "420.00", "Nova Additives"),
    "PRES": ("In-can Preservative", "Additive", "L", 18, 15, "780.00", "Nova Additives"),
    "DEF": ("Defoamer", "Additive", "L", 30, 5, "560.00", "Nova Additives"),
    "DRIER": ("Cobalt Drier", "Additive", "L", 15, 3, "950.00", "Nova Additives"),
}

# Ingredients per 100 units (L or kg) of each product.
RECIPES = {
    "PIE": [("BIND", 22, "L"), ("H2O", 34, "L"), ("TIO2", 18, "kg"), ("CACO3", 16, "kg"),
            ("HEC", 800, "g"), ("DISP", 1, "L"), ("PRES", 200, "ml"), ("DEF", 300, "ml")],
    "EXT": [("BIND", 30, "L"), ("H2O", 28, "L"), ("TIO2", 20, "kg"), ("TALC", 10, "kg"),
            ("DISP", 1.2, "L"), ("DEF", 400, "ml"), ("PRES", 200, "ml")],
    "DIS": [("CACO3", 55, "kg"), ("BIND", 8, "L"), ("H2O", 30, "L"), ("HEC", 1, "kg"),
            ("TIO2", 4, "kg"), ("PRES", 200, "ml")],
    "ENA": [("ALKYD", 45, "L"), ("MTO", 25, "L"), ("TIO2", 22, "kg"), ("TALC", 4, "kg"),
            ("DRIER", 1, "L")],
    "PRI": [("BIND", 15, "L"), ("H2O", 40, "L"), ("CACO3", 25, "kg"), ("TIO2", 6, "kg"),
            ("TALC", 10, "kg"), ("DISP", 800, "ml")],
    "WPR": [("BIND", 38, "L"), ("H2O", 20, "L"), ("TIO2", 12, "kg"), ("TALC", 15, "kg"),
            ("DEF", 500, "ml"), ("PRES", 200, "ml")],
}

# Quality parameters (general ones, then product-specific overrides).
PARAMETERS = [
    dict(parameter_name="Viscosity", parameter_code="VISC", unit="KU", min_value=90, max_value=110,
         is_mandatory=True, test_method="Stormer viscometer, 25 °C"),
    dict(parameter_name="Density", parameter_code="DENS", unit="g/ml", min_value="1.20",
         max_value="1.50", is_mandatory=True, test_method="Weight-per-litre cup"),
    dict(parameter_name="pH Value", parameter_code="PH", unit="pH", min_value="7.5",
         max_value="9.5", is_mandatory=True, test_method="pH meter"),
    dict(parameter_name="Drying Time (touch dry)", parameter_code="DRY", unit="min",
         min_value=None, max_value=60, is_mandatory=True, test_method="Touch-dry test, 27 °C"),
    dict(parameter_name="Coverage", parameter_code="COVER", unit="m²/L", min_value=10,
         max_value=None, is_mandatory=False, test_method="Spreading rate, 2 coats"),
    dict(parameter_name="Adhesion", parameter_code="ADH", unit="rating", min_value=4,
         max_value=5, is_mandatory=True, test_method="Cross-hatch tape test (0-5)"),
    dict(parameter_name="Colour Consistency", parameter_code="COLOUR", unit="",
         value_type="PASS_FAIL", min_value=None, max_value=None, is_mandatory=True,
         test_method="Visual match against the master panel"),
    dict(parameter_name="Finish Quality", parameter_code="FINISH", unit="",
         value_type="PASS_FAIL", min_value=None, max_value=None, is_mandatory=False,
         test_method="Visual inspection of the dried film"),
]
OVERRIDES = {  # product: parameters that replace the general ones for it
    "ENA": [dict(parameter_name="pH Value (not applicable)", parameter_code="PH", unit="pH",
                 min_value=0, max_value=14, is_mandatory=False,
                 test_method="Solvent-based: recorded for reference only"),
            dict(parameter_name="Drying Time (touch dry)", parameter_code="DRY", unit="min",
                 min_value=None, max_value=240, is_mandatory=True,
                 test_method="Touch-dry test, 27 °C")],
    "DIS": [dict(parameter_name="Density", parameter_code="DENS", unit="g/ml", min_value="1.40",
                 max_value="1.70", is_mandatory=True, test_method="Weight-per-litre cup")],
}

GOOD = {"VISC": 101, "DENS": "1.36", "PH": "8.4", "DRY": 35, "COVER": 12, "ADH": 5,
        "COLOUR": "PASS", "FINISH": "PASS"}

# The batch history: product, quantity, days ago it was completed (None = not
# completed), packs produced, quality outcome and passport.
BATCHES = [
    dict(key="PIE", qty=500, days=118, packs={"20 L": 10, "10 L": 25, "4 L": 12},
         quality="PASS", passport="ACTIVE"),
    dict(key="EXT", qty=400, days=96, packs={"20 L": 12, "10 L": 10, "4 L": 14},
         quality="PASS", passport="ACTIVE"),
    dict(key="DIS", qty=300, days=74, packs={"20 kg": 10, "10 kg": 6, "5 kg": 7},
         quality="FAIL", values={"VISC": 124, "DENS": "1.55"}),
    dict(key="ENA", qty=200, days=55, packs={"20 L": 6, "4 L": 18},
         quality="PASS", values={"DENS": "1.22", "PH": "", "DRY": 180},
         passport="REVOKED", revoke="Recall: gloss below specification in retained sample"),
    dict(key="PIE", qty=600, days=33, packs={"20 L": 15, "10 L": 20, "1 L": 96},
         quality="PASS", passport="ACTIVE"),
    dict(key="PRI", qty=400, days=14, packs={"20 L": 12, "10 L": 10, "4 L": 10},
         quality="IN_PROGRESS"),
    dict(key="WPR", qty=250, days=5, packs={"20 L": 8, "10 L": 8}, quality=None),
    dict(key="EXT", qty=300, status="IN_PROGRESS", progress=60),
    dict(key="PRI", qty=500, status="PLANNED"),
    dict(key="ENA", qty=150, status="PLANNED"),
    dict(key="DIS", qty=200, status="CANCELLED",
         reason="Customer order withdrawn before production began"),
]


class DemoError(Exception):
    pass


def demo_user_ids():
    rows = query_all("SELECT id, role FROM users WHERE email IN (%s, %s, %s)",
                     tuple(u["email"] for u in DEMO_USERS.values()))
    return {r["role"]: r["id"] for r in rows}


def _check(response, what):
    if response.status_code not in (200, 201):
        raise DemoError(f"Could not create {what}: {response.get_json()}")
    return response.get_json()["data"]


def _pack(client, maker_id, batch_id, packs):
    """Pack a quality-approved demo batch: {"20 L": 10, ...} in empty buckets
    (the buckets it needs are bought first, with a buffer, as a real plant would)."""
    from modules import packaging

    packaging.ensure_buckets(maker_id)
    sizes = {int(Decimal(size.split()[0])): n for size, n in packs.items()}
    rows = query_all("SELECT id, bucket_litres FROM raw_materials WHERE manufacturer_id = %s "
                     "AND bucket_litres IS NOT NULL", (maker_id,))
    for row in rows:  # what this packing uses, plus a buffer of 50 empty buckets per size
        _check(client.post("/api/inventory/adjustments", json={
            "raw_material_id": row["id"], "direction": "IN",
            "quantity": sizes.get(row["bucket_litres"], 0) + 50,
            "reason": "Empty buckets purchased"}), "bucket stock")
    form = {f"buckets_{size}": str(n) for size, n in sizes.items()}
    response = client.post(f"/manufacturer/packaging/batch/{batch_id}",
                           data={**form, "action": "confirm", "note": "Demo packaging"})
    if response.status_code != 302:
        raise DemoError(f"Could not pack demo batch {batch_id} (status {response.status_code}).")


def _shift_batch(batch_id, days):
    """Move a finished batch and everything recorded for it ``days`` into the past."""
    interval = f"INTERVAL {int(days)} DAY"
    for table, columns, key in (
        ("production_batches", ("created_at", "started_at", "completed_at", "cancelled_at",
                                "expiry_date"), "id"),
        ("production_events", ("created_at",), "batch_id"),
        ("finished_goods_inventory", ("manufactured_at", "created_at"), "batch_id"),
        ("inventory_transactions", ("created_at",), "batch_id"),
        ("production_consumption", ("recorded_at", "deducted_at"), "batch_id"),
        ("production_costs", ("calculated_at",), "batch_id"),
        ("production_expenses", ("expense_date", "created_at"), "batch_id"),
    ):
        sets = ", ".join(f"{c} = {c} - {interval}" for c in columns)
        execute(f"UPDATE {table} SET {sets} WHERE {key} = %s", (batch_id,))
    execute("UPDATE production_batches SET started_at = started_at - INTERVAL 2 DAY, "
            "created_at = created_at - INTERVAL 4 DAY, "
            "planned_start_date = DATE(started_at) WHERE id = %s", (batch_id,))


def seed(client_factory, log=print):
    """Create the demo accounts and records. ``client_factory`` returns a Flask
    test client of an app with CSRF checks off (used only inside this command)."""
    if demo_user_ids():
        raise DemoError("The demo accounts already exist. Run `flask --app app remove-demo` "
                        "first to recreate them.")
    with transaction():
        for role, user in DEMO_USERS.items():
            execute(
                "INSERT INTO users (full_name, company_name, email, phone, company_address, "
                "password_hash, role, account_status, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'APPROVED', NOW() - INTERVAL 150 DAY)",
                (user["full_name"], user["company_name"], user["email"], user["phone"],
                 user["company_address"], generate_password_hash(DEMO_PASSWORD), role),
            )
    maker_id = demo_user_ids()["MANUFACTURER"]
    client = client_factory()
    signed_in = client.post("/login", data={"email": DEMO_USERS["MANUFACTURER"]["email"],
                                            "password": DEMO_PASSWORD, "role": "MANUFACTURER"})
    if signed_in.status_code != 302:
        raise DemoError("Could not sign in as the demo manufacturer.")

    products = {k: _check(client.post("/api/products", json={**p, "status": "ACTIVE"}),
                          f"product {p['product_name']}") for k, p in PRODUCTS.items()}
    materials = {}
    for code, (name, category, unit, opening, minimum, price, supplier) in MATERIALS.items():
        materials[code] = _check(client.post("/api/raw-materials", json={
            "material_name": name, "material_code": f"RM-{code}", "category": category,
            "unit": unit, "opening_stock": opening, "minimum_stock": minimum,
            "unit_price": price, "supplier_name": supplier,
            "supplier_contact": "+91 20 0000 0000", "storage_location": "Main store",
            "status": "ACTIVE"}), f"raw material {name}")
    formulations = {}
    for key, lines in RECIPES.items():
        product = products[key]
        formulations[key] = _check(client.post("/api/formulations", json={
            "product_id": product["id"], "formulation_name": f"{product['product_name']} - standard",
            "batch_quantity": 100, "batch_unit": product["unit"], "status": "ACTIVE",
            "items": [{"raw_material_id": materials[c]["id"], "quantity": q, "unit": u}
                      for c, q, u in lines]}), f"formulation of {product['product_name']}")
    log(f"  {len(products)} paints, {len(materials)} raw materials, "
        f"{len(formulations)} formulations")

    params = {}
    for spec in PARAMETERS:
        params[spec["parameter_code"]] = _check(client.post("/api/quality/parameters", json={
            "value_type": "NUMERIC", "status": "ACTIVE", **spec}), spec["parameter_name"])
    for key, specs in OVERRIDES.items():
        for spec in specs:
            _check(client.post("/api/quality/parameters", json={
                "value_type": "NUMERIC", "status": "ACTIVE", "product_id": products[key]["id"],
                **spec}), f"{spec['parameter_name']} for {key}")

    # Everything that existed before production began is dated before it.
    execute("UPDATE inventory_transactions SET created_at = NOW() - INTERVAL 140 DAY "
            "WHERE manufacturer_id = %s", (maker_id,))
    for table in ("products", "raw_materials", "formulations", "quality_parameters"):
        execute(f"UPDATE {table} SET created_at = NOW() - INTERVAL 140 DAY "
                "WHERE manufacturer_id = %s", (maker_id,))

    counts = {"batches": 0, "tests": 0, "passports": 0}
    for spec in BATCHES:
        product, formulation = products[spec["key"]], formulations[spec["key"]]
        status = spec.get("status", "COMPLETED")
        batch = _check(client.post("/api/production/batches", json={
            "product_id": product["id"], "formulation_id": formulation["id"],
            "planned_quantity": spec["qty"], "unit": product["unit"],
            "status": "DRAFT" if status == "DRAFT" else "PLANNED",
            "planned_start_date": (date.today() + timedelta(days=3)).isoformat()
            if status in ("PLANNED", "DRAFT") else None,
            "notes": "Demo batch"}), f"batch of {product['product_name']}")
        counts["batches"] += 1
        base = f"/api/production/batches/{batch['id']}"
        if status == "CANCELLED":
            _check(client.post(f"{base}/status", json={"status": "CANCELLED",
                                                       "reason": spec["reason"]}), "cancellation")
            continue
        if status in ("PLANNED", "DRAFT"):
            continue
        _check(client.post(f"{base}/status", json={"status": "IN_PROGRESS"}), "start")
        if status == "IN_PROGRESS":
            _check(client.patch(f"{base}/progress", json={
                "progress": spec["progress"], "note": "Dispersion done, let-down in progress"}),
                "progress")
            continue

        # Actual use differs a little from the plan, as it does in a real plant.
        consumption = []
        for n, line in enumerate(batch["requirements"]):
            factor = Decimal("1") + Decimal((n % 5) - 2) / Decimal("100")
            consumption.append({"raw_material_id": line["raw_material_id"],
                                "actual_quantity": float(
                                    (Decimal(str(line["planned_quantity"])) * factor)
                                    .quantize(Decimal("0.001")))})
        # Completion records the quantity made; packing follows quality approval below.
        produced = sum(Decimal(size.split()[0]) * n for size, n in spec["packs"].items())
        _check(client.post(f"{base}/complete", json={
            "produced_quantity": str(produced),
            "consumption": consumption, "note": "Demo production run"}), "completion")
        # Labour, electricity and water: Operating Expenses (defaults apply), not per batch.
        _shift_batch(batch["id"], spec["days"])

        if spec["quality"] is None:
            continue
        tested_on = (date.today() - timedelta(days=spec["days"] - 1)).isoformat()
        test = _check(client.post(f"/api/quality/batches/{batch['id']}/tests", json={
            "tested_by_name": "Rohan Kulkarni (QC lab)", "test_date": tested_on}), "quality test")
        counts["tests"] += 1
        values = {**GOOD, **spec.get("values", {})}
        results = [{"parameter_id": r["parameter_id"], "value": values.get(r["parameter_code"], "")}
                   for r in test["results"]]
        if spec["quality"] == "IN_PROGRESS":
            partial = [r for r in results if r["value"] != ""][:2]  # testing under way
            _check(client.put(f"/api/quality/tests/{test['id']}/results",
                              json={"results": partial}), "partial results")
            continue
        remarks = ("All mandatory parameters within specification." if spec["quality"] == "PASS"
                   else "Viscosity above the limit. Batch held for rework.")
        _check(client.post(f"/api/quality/tests/{test['id']}/submit", json={
            "results": results, "remarks": remarks,
            "decision": "APPROVE" if spec["quality"] == "PASS" else "REJECT"}), "test submission")
        execute("UPDATE quality_tests SET submitted_at = %s + INTERVAL 15 HOUR WHERE id = %s",
                (tested_on, test["id"]))
        if spec["quality"] == "PASS":  # only approved paint is packed
            _pack(client, maker_id, batch["id"], spec["packs"])
        if spec.get("passport"):
            # No expiry date sent: the passport takes the batch's (manufacture + shelf life).
            passport = _check(client.post("/api/passports", json={
                "batch_id": batch["id"]}), "passport")
            counts["passports"] += 1
            if spec["passport"] == "REVOKED":
                _check(client.post(f"/api/passports/{passport['passport_code']}/revoke",
                                   json={"reason": spec["revoke"]}), "revocation")
    log(f"  {counts['batches']} production batches, {counts['tests']} quality tests, "
        f"{counts['passports']} product passports")
    counts["purchases"] = seed_purchases(maker_id, materials, log)
    counts["orders"] = seed_orders(client_factory, log)
    return counts


# --- Stage 3: raw material purchases (recorded after production, so the movement
# history stays in date order). The two low-stock materials are left low.
# code: (quantity, price paid per unit, invoice reference)
PURCHASES = {
    "TIO2": (500, "305.00", "KPL/2041"),
    "BIND": (800, "142.50", "SP-7718"),
    "CACO3": (1000, None, "DM-0932"),
}


def seed_purchases(maker_id, materials, log=print):
    from modules.inventory import record_purchase

    for code, (quantity, price, reference) in PURCHASES.items():
        supplier = MATERIALS[code][6]
        record_purchase(maker_id, maker_id, materials[code]["id"], Decimal(quantity), supplier,
                        Decimal(price) if price else None, reference)
    log(f"  {len(PURCHASES)} raw material purchases")
    return len(PURCHASES)


# --- Phase 6: orders between the demo accounts ---------------------------------------------
# (buyer, product key, pack size -> packs, final status, days ago, extra)
DISTRIBUTOR_ORDERS = [
    ("DISTRIBUTOR", {("PIE", "20 L"): 8, ("EXT", "20 L"): 6}, "DELIVERED", 70, {}),
    ("DISTRIBUTOR", {("PIE", "10 L"): 12, ("EXT", "10 L"): 6}, "DELIVERED", 40, {}),
    ("DISTRIBUTOR", {("EXT", "4 L"): 10}, "REJECTED", 20,
     {"reason": "Credit limit reached for this month"}),
    # Only quality-approved, packed paint is sold (the primer and putty batches are
    # still pending or in quality testing, so they are not offered).
    ("DISTRIBUTOR", {("PIE", "20 L"): 4, ("PIE", "4 L"): 6}, "DISPATCHED", 5, {}),
    ("DISTRIBUTOR", {("EXT", "20 L"): 5}, "STOCK_RESERVED", 3, {}),
    ("DISTRIBUTOR", {("EXT", "10 L"): 4}, "PENDING", 1, {}),
]
DEALER_ORDERS = [
    ("DEALER", {("PIE", "20 L"): 3}, "DELIVERED", 50, {}),
    ("DEALER", {("PIE", "10 L"): 4, ("EXT", "20 L"): 2}, "DELIVERED", 25, {}),
    ("DEALER", {("EXT", "20 L"): 1}, "CANCELLED", 10, {"reason": "Customer changed the colour"}),
    ("DEALER", {("EXT", "10 L"): 3}, "DISPATCHED", 4, {}),
    ("DEALER", {("PIE", "20 L"): 2}, "PROCESSING", 2, {}),
    ("DEALER", {("PIE", "10 L"): 2}, "PENDING", 1, {}),
]
TRANSPORTERS = ["VRL Logistics", "Gati Express", "Sahyadri Roadlines"]
DISTRIBUTOR_MARKUP = Decimal("1.12")
# Days after the order date at which each step happened.
STEP_OFFSET = {"PENDING": 0, "ACCEPTED": 1, "STOCK_RESERVED": 1, "PROCESSING": 1,
               "READY_FOR_DISPATCH": 2, "DISPATCHED": 2, "IN_TRANSIT": 2, "DELIVERED": 5,
               "REJECTED": 1, "CANCELLED": 1}


class _AsUser:
    """A test client whose requests are always made as its own signed-in user.

    The seed command runs inside one application context, which every request
    of every test client then shares; Flask-Login caches the signed-in user on
    it (``g._login_user``), so the cache is cleared before each request.
    """

    def __init__(self, client):
        self.client = client

    def __getattr__(self, method):
        call = getattr(self.client, method)

        def request(*args, **kwargs):
            g.pop("_login_user", None)
            return call(*args, **kwargs)
        return request


def _signed_in(client_factory, role):
    client = _AsUser(client_factory())
    response = client.post("/login", data={"email": DEMO_USERS[role]["email"],
                                           "password": DEMO_PASSWORD, "role": role})
    if response.status_code != 302:
        raise DemoError(f"Could not sign in as the demo {role_label(role).lower()}.")
    return client


def _date_order(order_id, number, days):
    """Spread an order's steps over the days after ``days`` ago."""
    def at(status):
        return f"NOW() - INTERVAL {max(days - STEP_OFFSET[status], 0)} DAY"
    cases = " ".join(f"WHEN '{s}' THEN {at(s)}" for s in STEP_OFFSET)
    execute(f"UPDATE order_status_history SET created_at = CASE status {cases} END "
            "WHERE order_id = %s", (order_id,))
    execute(f"UPDATE orders SET created_at = {at('PENDING')}, "
            f"accepted_at = IF(accepted_at IS NULL, NULL, {at('ACCEPTED')}), "
            f"closed_at = IF(closed_at IS NULL, NULL, {at('REJECTED')}), "
            f"delivered_at = IF(delivered_at IS NULL, NULL, {at('DELIVERED')}), "
            f"requested_delivery_date = DATE({at('PENDING')}) + INTERVAL 7 DAY WHERE id = %s",
            (order_id,))
    execute(f"UPDATE dispatches SET created_at = {at('PROCESSING')}, "
            f"dispatch_date = IF(dispatch_date IS NULL, NULL, DATE({at('DISPATCHED')})), "
            f"dispatched_at = IF(dispatched_at IS NULL, NULL, {at('DISPATCHED')}), "
            f"expected_delivery_date = DATE({at('DISPATCHED')}) + INTERVAL 4 DAY, "
            f"delivered_at = IF(delivered_at IS NULL, NULL, {at('DELIVERED')}) "
            "WHERE order_id = %s", (order_id,))
    moves = {"RESERVATION": "ACCEPTED", "RESERVATION_RELEASE": "REJECTED",
             "DISPATCH": "DISPATCHED", "RECEIPT": "DELIVERED"}
    for movement, status in moves.items():
        execute(f"UPDATE inventory_transactions SET created_at = {at(status)} "
                "WHERE movement_type = %s AND reason LIKE %s",
                (movement, f"Order {number}%"))
        execute(f"UPDATE distributor_stock_movements SET created_at = {at(status)} "
                "WHERE movement_type = %s AND order_id = %s", (movement, order_id))
    execute(f"UPDATE order_allocations SET created_at = {at('ACCEPTED')}, "
            f"dispatched_at = IF(dispatched_at IS NULL, NULL, {at('DISPATCHED')}), "
            f"released_at = IF(released_at IS NULL, NULL, {at('REJECTED')}) "
            "WHERE order_id = %s", (order_id,))
    execute(f"UPDATE distributor_stock s JOIN distributor_stock_movements m "
            f"ON m.stock_id = s.id AND m.movement_type = 'RECEIPT' AND m.order_id = %s "
            f"SET s.first_received_at = LEAST(s.first_received_at, {at('DELIVERED')})",
            (order_id,))


def _run_order(clients, ids, products, spec, number_in_run):
    buyer_role, lines, final, days, extra = spec
    supplier_role = "MANUFACTURER" if buyer_role == "DISTRIBUTOR" else "DISTRIBUTOR"
    buyer, supplier = clients[buyer_role], clients[supplier_role]
    order = _check(buyer.post("/api/orders", json={
        "supplier_id": ids[supplier_role],
        "items": [{"product_id": products[key]["id"], "pack_size": size, "quantity": n}
                  for (key, size), n in lines.items()],
        "notes": "Demo order"}), f"{role_label(buyer_role).lower()} order")
    path = f"/api/orders/{order['order_number']}"
    if final == "PENDING":
        pass
    elif final == "REJECTED":
        _check(supplier.post(f"{path}/reject", json={"reason": extra["reason"]}), "rejection")
    else:
        _check(supplier.post(f"{path}/accept"), "acceptance")
        if final == "CANCELLED":
            # A confirmed order is cancelled on request, approved by the supplier.
            _check(buyer.post(f"{path}/cancel-request", json={"reason": extra["reason"]}),
                   "cancellation request")
            _check(supplier.post(f"{path}/cancel-request/approve"), "cancellation")
        elif final == "PROCESSING":
            _check(supplier.post(f"{path}/process"), "processing")
        elif final != "STOCK_RESERVED":
            transporter = TRANSPORTERS[number_in_run % len(TRANSPORTERS)]
            _check(supplier.post(f"{path}/dispatch", json={
                "transporter_name": transporter, "transporter_contact": "+91 20 4000 1200",
                "vehicle_number": f"MH12AB{4100 + number_in_run}",
                "tracking_number": f"LR-{80310 + number_in_run}",
                "status": "DISPATCHED"}), "dispatch")
            if final == "DELIVERED":
                _check(buyer.post(f"{path}/confirm-delivery"), "delivery")
    _date_order(order["id"], order["order_number"], days)


def seed_orders(client_factory, log=print):
    """Orders between the demo accounts in every state (Phase 6)."""
    ids = demo_user_ids()
    maker = ids["MANUFACTURER"]
    clients = {role: _signed_in(client_factory, role) for role in DEMO_USERS}
    products = {key: query_one("SELECT id FROM products WHERE manufacturer_id = %s "
                               "AND product_code = %s", (maker, spec["product_code"]))
                for key, spec in PRODUCTS.items()}
    if any(p is None for p in products.values()):
        raise DemoError("The demo paints are missing; run remove-demo and seed-demo again.")
    for n, spec in enumerate(DISTRIBUTOR_ORDERS):
        _run_order(clients, ids, products, spec, n)
    # The distributor sells on at its purchase price plus a margin.
    for row in query_all("SELECT DISTINCT product_id, pack_size, purchase_price "
                         "FROM distributor_stock WHERE distributor_id = %s",
                         (ids["DISTRIBUTOR"],)):
        _check(clients["DISTRIBUTOR"].put("/api/distributor/stock/price", json={
            "product_id": row["product_id"], "pack_size": row["pack_size"],
            "selling_price": str((row["purchase_price"] * DISTRIBUTOR_MARKUP)
                                 .quantize(Decimal("1")))}), "customer price")
    for n, spec in enumerate(DEALER_ORDERS):
        _run_order(clients, ids, products, spec, n + len(DISTRIBUTOR_ORDERS))
    total = len(DISTRIBUTOR_ORDERS) + len(DEALER_ORDERS)
    log(f"  {total} orders ({len(DISTRIBUTOR_ORDERS)} dealer, "
        f"{len(DEALER_ORDERS)} customer) with dispatches and dealer stock")
    return total


def has_orders():
    ids = demo_user_ids()
    if not ids:
        return False
    return bool(query_one("SELECT COUNT(*) AS n FROM orders WHERE buyer_id IN (%s, %s)",
                          (ids.get("DISTRIBUTOR", 0), ids.get("DEALER", 0)))["n"])


def remove(log=print):
    """Delete the demo accounts and everything recorded for them."""
    ids = demo_user_ids()
    if not ids:
        return False
    maker = ids.get("MANUFACTURER")
    user_ids = tuple(ids.values())
    marks = ", ".join(["%s"] * len(user_ids))
    with transaction():
        # Phase 6: orders the demo accounts placed or received, and stock
        # held from the demo manufacturer's lots (they RESTRICT its lots).
        execute(f"DELETE FROM orders WHERE buyer_id IN ({marks}) OR supplier_id IN ({marks})",
                user_ids + user_ids)
        execute(f"DELETE FROM distributor_stock WHERE distributor_id IN ({marks}) "
                f"OR manufacturer_id IN ({marks})", user_ids + user_ids)
        if maker:
            for table in ("packaging_runs", "digital_product_passports", "quality_test_results",
                          "quality_tests",
                          "quality_parameters", "inventory_transactions",
                          "finished_goods_inventory", "production_costs", "production_expenses",
                          "production_events", "production_consumption", "production_batches",
                          "formulation_items", "formulations", "products", "raw_materials"):
                if table == "formulation_items":
                    execute("DELETE i FROM formulation_items i JOIN formulations f "
                            "ON f.id = i.formulation_id WHERE f.manufacturer_id = %s", (maker,))
                else:
                    execute(f"DELETE FROM {table} WHERE manufacturer_id = %s", (maker,))
        execute(f"DELETE FROM activity_log WHERE user_id IN ({marks}) OR actor_id IN ({marks})",
                user_ids + user_ids)
        execute("DELETE FROM login_attempts WHERE email IN (%s, %s, %s)",
                tuple(u["email"] for u in DEMO_USERS.values()))
        execute(f"DELETE FROM users WHERE id IN ({marks})", user_ids)
    log(f"Removed {len(ids)} demo accounts and their records.")
    return True


def demo_client_factory(app):
    """A test client of ``app`` with CSRF checks off, for the seed command only."""
    def factory():
        app.config["WTF_CSRF_ENABLED"] = False
        return app.test_client()
    return factory


def sign_in_details():
    return [(role_label(role), u["email"], DEMO_PASSWORD) for role, u in DEMO_USERS.items()]


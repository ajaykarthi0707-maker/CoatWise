"""Phase 5 tests - Quality Control and Digital Product Passports: the full
workflow from a completed production batch to a scanned passport, automatic
PASSED / FAILED evaluation, passport rules, the public QR page, distributor
and dealer access, permissions, database rules and persistence after a
restart. Run with:  python -m pytest -v tests/test_phase5.py"""
import re
import threading
from datetime import date, timedelta

import pymysql
import pytest

from app import create_app
from database import db
from modules import passports as passport_module
from modules import quality as quality_module
from modules.catalog_common import CatalogError
from tests.conftest import ADMIN_EMAIL, PASSWORD, TEST_DB_NAME
from tests.test_phase3 import _sign_in, maker, rival  # noqa: F401  (fixtures)
from tests.test_phase4 import (
    new_batch,
    pack_in_buckets,
    q1,
    qall,
    run_batch,
    setup_recipe,
    start,
    stock_buckets,
)


# --- Helpers --------------------------------------------------------------------------
def add_parameter(client, expected=201, **overrides):
    payload = {"parameter_name": "Viscosity", "parameter_code": "VISC", "unit": "KU",
               "value_type": "NUMERIC", "min_value": 90, "max_value": 110,
               "is_mandatory": True, "test_method": "Stormer viscometer", "status": "ACTIVE"}
    payload.update(overrides)
    response = client.post("/api/quality/parameters", json=payload)
    assert response.status_code == expected, response.get_json()
    return response.get_json()["data"] if expected == 201 else response.get_json()


def standard_parameters(client):
    """Three mandatory numeric limits, one mandatory pass/fail check and an
    optional coverage parameter (illustrative limits, set by the test)."""
    return {
        "visc": add_parameter(client),
        "dens": add_parameter(client, parameter_name="Density", parameter_code="DENS",
                              unit="g/ml", min_value="1.2", max_value="1.5"),
        "ph": add_parameter(client, parameter_name="pH Value", parameter_code="PH", unit="pH",
                            min_value="7.5", max_value="9.5"),
        "colour": add_parameter(client, parameter_name="Colour Consistency",
                                parameter_code="COLOUR", unit="", value_type="PASS_FAIL",
                                min_value=None, max_value=None),
        "cover": add_parameter(client, parameter_name="Coverage", parameter_code="COVER",
                               unit="m²/L", min_value=10, max_value=None, is_mandatory=False),
    }


GOOD = {"visc": 100, "dens": "1.35", "ph": "8.2", "colour": "PASS", "cover": 12}


def completed_batch(client):
    """A Phase 4 batch run from plan to completion (TEST 1)."""
    product, materials, formulation = setup_recipe(client)
    for material in materials.values():  # enough stock for several batches
        response = client.post("/api/inventory/adjustments", json={
            "raw_material_id": material["id"], "direction": "IN", "quantity": 1000,
            "reason": "Stock for quality tests"})
        assert response.status_code in (200, 201), response.get_json()
    batch = run_batch(client, product, formulation, pack=False)  # Pending Quality Test
    assert batch["status"] == "COMPLETED"
    return product, formulation, batch


def pack(client, batch):
    """Pack an approved batch (5 x 20 L buckets), as needed before its passport."""
    stock_buckets(client)
    pack_in_buckets(client, batch["id"], [{"pack_size": "20 L", "packs": 5}])


def start_test(client, batch, expected=201, **body):
    response = client.post(f"/api/quality/batches/{batch['id']}/tests", json=body)
    assert response.status_code == expected, response.get_json()
    return response.get_json()["data"] if expected == 201 else response.get_json()


def entries(params, values):
    return [{"parameter_id": params[k]["id"], "value": v} for k, v in values.items()]


def save(client, test, params, values, expected=200, **extra):
    response = client.put(f"/api/quality/tests/{test['id']}/results",
                          json={"results": entries(params, values), **extra})
    assert response.status_code == expected, response.get_json()
    return response.get_json()


def submit(client, test, params=None, values=None, expected=200, **extra):
    body = {**extra}
    if values:
        body["results"] = entries(params, values)
    response = client.post(f"/api/quality/tests/{test['id']}/submit", json=body)
    assert response.status_code == expected, response.get_json()
    return response.get_json()


def submitted_batch(client, values=None):
    """A completed batch with a submitted test. Returns (batch, test, params)."""
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    result = submit(client, test, params, values or GOOD)["data"]
    if result["status"] == "PASSED":
        pack(client, batch)
    return batch, result, params


def issue(client, batch, expected=201, **body):
    response = client.post("/api/passports", json={"batch_id": batch["id"], **body})
    assert response.status_code == expected, response.get_json()
    return response.get_json()["data"] if expected == 201 else response.get_json()


def passed_passport(client):
    batch, test, params = submitted_batch(client)
    assert test["status"] == "PASSED"
    return batch, test, issue(client, batch)


def count(app, table):
    return q1(app, f"SELECT COUNT(*) AS n FROM {table}")["n"]


# =========================================================================================
# TEST 1-2: completed batches reach Quality Control
# =========================================================================================
def test_completed_batch_appears_in_quality_control(app, client, maker):
    product, formulation, batch = completed_batch(client)
    other = new_batch(client, product, formulation)  # planned, not completed
    start(client, other["id"])

    rows = client.get("/api/quality/batches").get_json()["data"]
    assert [(r["batch_code"], r["qc_status"]) for r in rows] == [(batch["batch_code"], "PENDING")]
    assert rows[0]["product_name"] == "Premium Interior Emulsion" and rows[0]["test_id"] is None

    page = client.get("/manufacturer/quality-control/batches").get_data(as_text=True)
    assert batch["batch_code"] in page and other["batch_code"] not in page
    assert "Start test" in page
    stats = client.get("/api/quality/stats").get_json()["data"]
    assert stats["completed"] == 1 and stats["pending"] == 1 and stats["tested"] == 0
    assert stats["pass_rate"] is None


def test_only_completed_batches_can_be_tested(client, maker):
    add_parameter(client)
    product, formulation, _ = completed_batch(client)
    running = new_batch(client, product, formulation)
    start(client, running["id"])
    body = start_test(client, running, expected=409)
    assert "Only a completed production batch" in body["error"]["message"]


def test_starting_a_test_copies_the_parameters_that_apply(app, client, maker):
    params = standard_parameters(client)
    add_parameter(client, parameter_name="Gloss", parameter_code="GLOSS", unit="GU",
                  min_value=5, max_value=None, status="INACTIVE")
    _, _, batch = completed_batch(client)

    test = start_test(client, batch, tested_by_name="Meera (QC lab)")
    assert re.fullmatch(rf"QT-{maker['id']:03d}-00001", test["test_code"])
    assert test["status"] == "IN_PROGRESS" and test["tested_by_name"] == "Meera (QC lab)"
    assert test["test_date"] == date.today().isoformat()
    names = [r["parameter_name"] for r in test["results"]]
    assert sorted(names) == sorted(["Viscosity", "Density", "pH Value", "Colour Consistency",
                                    "Coverage"])  # the inactive parameter is left out
    assert names[-1] == "Coverage"  # optional parameters come last
    visc = next(r for r in test["results"] if r["parameter_code"] == "VISC")
    assert (visc["min_value"], visc["max_value"], visc["limits"]) == (90.0, 110.0, "90 – 110 KU")
    assert visc["outcome"] is None and test["summary"]["mandatory"] == 4

    # Later changes to the parameter do not alter the test that already started.
    client.put(f"/api/quality/parameters/{params['visc']['id']}", json={"max_value": 95})
    again = client.get(f"/api/quality/tests/{test['id']}").get_json()["data"]
    assert next(r for r in again["results"] if r["parameter_code"] == "VISC")["max_value"] == 110.0
    rows = client.get("/api/quality/batches").get_json()["data"]
    assert rows[0]["qc_status"] == "IN_PROGRESS" and rows[0]["test_code"] == test["test_code"]


# =========================================================================================
# TEST 3-4: automatic evaluation
# =========================================================================================
def test_values_within_limits_pass(app, client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)

    saved = save(client, test, params, GOOD)["data"]
    assert saved["status"] == "IN_PROGRESS"  # saving does not decide the result
    assert {r["parameter_code"]: r["outcome"] for r in saved["results"]} == {
        "VISC": "PASS", "DENS": "PASS", "PH": "PASS", "COLOUR": "PASS", "COVER": "PASS"}

    result = submit(client, test, remarks="All within specification.")["data"]
    assert result["status"] == "PASSED" and result["submitted_at"]
    assert result["remarks"] == "All within specification."
    stats = client.get("/api/quality/stats").get_json()["data"]
    assert (stats["tested"], stats["passed"], stats["failed"], stats["pass_rate"]) == (1, 1, 0, 100.0)
    row = q1(app, "SELECT status, submitted_by FROM quality_tests WHERE id = %s", (test["id"],))
    assert row == {"status": "PASSED", "submitted_by": maker["id"]}


def test_a_mandatory_parameter_out_of_limits_fails_the_batch(client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)

    result = submit(client, test, params, {**GOOD, "visc": 120})["data"]
    assert result["status"] == "FAILED"
    assert result["summary"]["failed_mandatory"] == ["Viscosity"]
    outcomes = {r["parameter_code"]: r["outcome"] for r in result["results"]}
    assert outcomes["VISC"] == "FAIL" and outcomes["DENS"] == "PASS"
    stats = client.get("/api/quality/stats").get_json()["data"]
    assert (stats["passed"], stats["failed"], stats["pass_rate"]) == (0, 1, 0.0)


@pytest.mark.parametrize("change, status", [
    ({"visc": 90, "ph": "9.5"}, "PASSED"),       # limits are inclusive
    ({"visc": "89.9999"}, "FAILED"),             # just below the minimum
    ({"dens": "1.5001"}, "FAILED"),              # just above the maximum
    ({"colour": "FAIL"}, "FAILED"),              # a mandatory pass/fail check
    ({"cover": 4}, "PASSED"),                    # optional parameters never fail a batch
])
def test_evaluation_rules(client, maker, change, status):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    assert submit(client, test, params, {**GOOD, **change})["data"]["status"] == status


def test_submit_needs_every_mandatory_value(client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    body = submit(client, test, params, {"visc": 100, "dens": "1.3"}, expected=400)
    assert "pH Value" in body["error"]["message"]
    assert "Colour Consistency" in body["error"]["message"]
    assert "Coverage" not in body["error"]["message"]  # optional
    data = client.get(f"/api/quality/tests/{test['id']}").get_json()["data"]
    assert data["status"] == "IN_PROGRESS"
    assert all(r["outcome"] is None for r in data["results"])  # rolled back with the refusal


def test_submitted_results_are_final(client, maker):
    batch, test, params = submitted_batch(client)
    body = save(client, test, params, {"visc": 200}, expected=409)
    assert "final" in body["error"]["message"]
    submit(client, test, params, GOOD, expected=409)
    assert client.post(f"/api/quality/tests/{test['id']}/refresh").status_code == 409
    again = client.get(f"/api/quality/tests/{test['id']}").get_json()["data"]
    assert again["status"] == "PASSED"
    assert next(r for r in again["results"] if r["parameter_code"] == "VISC")["numeric_value"] == 100.0


def test_each_batch_is_tested_once(app, client, maker):
    add_parameter(client)
    _, _, batch = completed_batch(client)
    start_test(client, batch)
    body = start_test(client, batch, expected=409)
    assert "already has a quality test" in body["error"]["message"]
    assert count(app, "quality_tests") == 1


def test_testing_needs_a_mandatory_parameter(client, maker):
    add_parameter(client, is_mandatory=False)
    _, _, batch = completed_batch(client)
    body = start_test(client, batch, expected=400)
    assert "mandatory quality parameter" in body["error"]["message"]


@pytest.mark.parametrize("values, field, message", [
    ({"visc": "abc"}, "value_{visc}", "must be a number"),
    ({"visc": "100.12345"}, "value_{visc}", "at most 4 decimal places"),
    ({"colour": "MAYBE"}, "value_{colour}", "choose pass or fail"),
])
def test_invalid_result_values_are_rejected(client, maker, values, field, message):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    body = save(client, test, params, values, expected=400)
    key = field.format(**{k: v["id"] for k, v in params.items()})
    assert message in body["error"]["fields"][key]


def test_invalid_test_header_and_unknown_parameters(client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    body = save(client, test, params, GOOD, expected=400, test_date=tomorrow, tested_by_name=" ")
    assert "future" in body["error"]["fields"]["test_date"]
    assert "tested_by_name" in body["error"]["fields"]
    body = save(client, test, params, GOOD, expected=400, test_date="2001-01-01")
    assert "before the batch was completed" in body["error"]["fields"]["test_date"]
    response = client.put(f"/api/quality/tests/{test['id']}/results",
                          json={"results": [{"parameter_id": 999999, "value": 1}]})
    assert response.status_code == 400
    assert client.put(f"/api/quality/tests/{test['id']}/results",
                      json={"results": "nope"}).status_code == 400
    assert start_test(client, batch, expected=409)  # still one test
    _, _, other = completed_batch_again(client)
    assert start_test(client, other, expected=400, test_date=tomorrow)["error"]["fields"]["test_date"]


def completed_batch_again(client):
    """A second completed batch of the same product (recipe already exists)."""
    product = client.get("/api/products").get_json()["data"][0]
    formulation = client.get("/api/formulations").get_json()["data"][0]
    return product, formulation, run_batch(client, product, formulation, pack=False)


def test_product_specific_parameter_overrides_the_general_one(client, maker):
    add_parameter(client)  # general viscosity 90-110
    product, formulation, batch = completed_batch(client)
    add_parameter(client, product_id=product["id"], min_value=120, max_value=130)
    test = start_test(client, batch)
    visc = [r for r in test["results"] if r["parameter_code"] == "VISC"]
    assert len(visc) == 1 and visc[0]["min_value"] == 120.0


def test_reloading_parameters_keeps_entered_values(client, maker):
    params = standard_parameters(client)
    _, _, batch = completed_batch(client)
    test = start_test(client, batch)
    save(client, test, params, {"visc": 100, "dens": "1.3"})
    client.put(f"/api/quality/parameters/{params['dens']['id']}", json={"max_value": "1.25"})
    client.put(f"/api/quality/parameters/{params['cover']['id']}", json={"status": "INACTIVE"})
    add_parameter(client, parameter_name="Drying Time", parameter_code="DRY", unit="min",
                  min_value=None, max_value=60)

    data = client.post(f"/api/quality/tests/{test['id']}/refresh").get_json()["data"]
    by_code = {r["parameter_code"]: r for r in data["results"]}
    assert "COVER" not in by_code and "DRY" in by_code
    assert by_code["VISC"]["numeric_value"] == 100.0 and by_code["VISC"]["outcome"] == "PASS"
    assert by_code["DENS"]["max_value"] == 1.25 and by_code["DENS"]["outcome"] == "FAIL"


# =========================================================================================
# Quality parameters
# =========================================================================================
@pytest.mark.parametrize("change, field, message", [
    ({"min_value": None, "max_value": None}, "min_value", "Set a minimum, a maximum or both"),
    ({"min_value": 120, "max_value": 100}, "max_value", "must not be lower"),
    ({"parameter_name": ""}, "parameter_name", "required"),
    ({"parameter_code": "bad code!"}, "parameter_code", "may use only"),
    ({"value_type": "TEXT"}, "value_type", "numeric or pass"),
    ({"min_value": "x"}, "min_value", "must be a number"),
    ({"product_id": 999999}, "product_id", "Choose one of your products"),
])
def test_invalid_parameters_are_rejected(client, maker, change, field, message):
    body = add_parameter(client, expected=400, **change)
    assert message in body["error"]["fields"][field]


def test_parameter_rules(app, client, maker, rival):
    product, _, _ = completed_batch(client)
    pass_fail = add_parameter(client, parameter_code="FIN", parameter_name="Finish Quality",
                              value_type="PASS_FAIL", min_value=1, max_value=2)
    assert (pass_fail["min_value"], pass_fail["max_value"], pass_fail["limits"]) == (None, None, "Pass / fail")
    add_parameter(client)
    duplicate = add_parameter(client, expected=409)
    assert "already exists" in duplicate["error"]["message"]
    # The same code may be used again for one product (it overrides the general one) ...
    add_parameter(client, product_id=product["id"])
    # ... and by another manufacturer, who cannot use this manufacturer's product.
    rival_client, _ = rival
    assert rival_client.post("/api/quality/parameters", json={
        "parameter_name": "Viscosity", "parameter_code": "VISC", "min_value": 1}).status_code == 201
    assert rival_client.post("/api/quality/parameters", json={
        "parameter_name": "Viscosity", "parameter_code": "V2", "min_value": 1,
        "product_id": product["id"]}).status_code == 400

    negative = add_parameter(client, parameter_code="TEMP", parameter_name="Freeze-thaw",
                             min_value=-5, max_value=None)
    assert negative["limits"] == "≥ -5 KU"
    listed = client.get("/api/quality/parameters?product_id=all").get_json()["data"]
    assert {p["parameter_code"] for p in listed} == {"FIN", "VISC", "TEMP"}


def test_used_parameters_cannot_be_deleted(app, client, maker):
    params = standard_parameters(client)
    unused = add_parameter(client, parameter_code="UNUSED", parameter_name="Unused")
    _, _, batch = completed_batch(client)
    client.put(f"/api/quality/parameters/{unused['id']}", json={"status": "INACTIVE"})
    start_test(client, batch)
    response = client.delete(f"/api/quality/parameters/{params['visc']['id']}")
    assert response.status_code == 409 and "Deactivate it instead" in response.get_json()["error"]["message"]
    assert client.delete(f"/api/quality/parameters/{unused['id']}").status_code == 200
    assert q1(app, "SELECT COUNT(*) AS n FROM quality_parameters WHERE id = %s", (unused["id"],))["n"] == 0


# =========================================================================================
# TEST 5-6: passports
# =========================================================================================
def test_failed_batch_cannot_receive_a_passport(app, client, maker):
    batch, test, _ = submitted_batch(client, {**GOOD, "ph": 11})
    assert test["status"] == "FAILED"
    body = issue(client, batch, expected=409)
    assert "FAILED quality testing" in body["error"]["message"]
    assert count(app, "digital_product_passports") == 0
    page = client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]},
                       follow_redirects=True)
    assert b"cannot receive a product passport" in page.data
    assert count(app, "digital_product_passports") == 0


def test_untested_or_unfinished_batches_cannot_receive_a_passport(app, client, maker):
    add_parameter(client)
    _, _, batch = completed_batch(client)
    assert "not been quality tested" in issue(client, batch, expected=409)["error"]["message"]
    start_test(client, batch)
    assert "not finished" in issue(client, batch, expected=409)["error"]["message"]
    assert count(app, "digital_product_passports") == 0


def test_passport_for_a_passed_batch(app, client, maker):
    batch, test, passport = passed_passport(client)
    assert re.fullmatch(rf"DPP-{maker['id']:03d}-00001", passport["passport_code"])
    assert re.fullmatch(r"[0-9a-f]{32}", passport["verify_token"])
    assert passport["verify_url"].endswith(f"/verify/{passport['verify_token']}")
    assert passport["status"] == "ACTIVE" and passport["validity"] == "VALID"
    assert (passport["batch_code"], passport["product_name"], passport["manufacturer_name"]) == (
        batch["batch_code"], "Premium Interior Emulsion", "ABC Paint Industries")
    assert passport["quantity_produced"] == 100.0 and passport["quantity_unit"] == "L"
    assert passport["manufacturing_date"] == batch["completed_at"][:10]
    # No date entered: the passport takes the batch's expiry (manufacture + 24 months for
    # an Interior Emulsion), so it never shows "Not applicable".
    made = date.fromisoformat(passport["manufacturing_date"])
    expected = made.replace(year=made.year + 2) if (made.month, made.day) != (2, 29) else \
        date(made.year + 2, 2, 28)
    assert passport["expiry_date"] == expected.isoformat() and passport["quality_status"] == "PASSED"
    assert len(passport["quality_results"]) == 5
    assert passport["quality_test_id"] == test["id"]

    # The QR code holds the public verification link and is unique to the passport.
    svg = client.get(f"/manufacturer/passports/{passport['passport_code']}/qr.svg")
    assert svg.status_code == 200 and svg.mimetype == "image/svg+xml"
    with app.test_request_context():
        expected = passport_module.qr_svg(passport["verify_token"])
    assert svg.data == expected and b"<svg" in svg.data
    download = client.get(f"/manufacturer/passports/{passport['passport_code']}/qr.svg?download=1")
    assert "attachment" in download.headers["Content-Disposition"]

    _, _, second = completed_batch_again(client)
    submit(client, start_test(client, second), current_params(client), GOOD)
    assert "not been packed" in issue(client, second, expected=409)["error"]["message"]
    pack(client, second)
    other = issue(client, second, expiry_date=(date.today() + timedelta(days=730)).isoformat())
    assert other["passport_code"].endswith("-00002")
    assert other["verify_token"] != passport["verify_token"]
    assert client.get(f"/manufacturer/passports/{other['passport_code']}/qr.svg").data != svg.data


def current_params(client):
    """The standard parameters, keyed as in standard_parameters()."""
    keys = {"VISC": "visc", "DENS": "dens", "PH": "ph", "COLOUR": "colour", "COVER": "cover"}
    rows = client.get("/api/quality/parameters").get_json()["data"]
    return {keys[r["parameter_code"]]: r for r in rows if r["parameter_code"] in keys}


def test_duplicate_passports_are_prevented(app, client, maker):
    batch, _, passport = passed_passport(client)
    body = issue(client, batch, expected=409)
    assert passport["passport_code"] in body["error"]["message"]
    assert count(app, "digital_product_passports") == 1
    # The database refuses a second passport for the batch even without the check.
    with app.app_context():
        with pytest.raises(pymysql.err.IntegrityError):
            db.execute(
                "INSERT INTO digital_product_passports (manufacturer_id, passport_number, "
                "passport_code, verify_token, batch_id, quality_test_id, product_id, "
                "manufacturer_name, manufacturer_address, product_name, product_code, category, "
                "paint_type, packaging_sizes, batch_code, formulation_version, quantity_produced, "
                "quantity_unit, manufactured_at, manufacturing_date, approved_at) "
                "SELECT manufacturer_id, 99, 'DPP-X', REPEAT('a', 32), batch_id, quality_test_id, "
                "product_id, manufacturer_name, manufacturer_address, product_name, product_code, "
                "category, paint_type, packaging_sizes, batch_code, formulation_version, "
                "quantity_produced, quantity_unit, manufactured_at, manufacturing_date, approved_at "
                "FROM digital_product_passports")


def test_concurrent_passport_requests_issue_one_passport(app, client, maker):
    batch, _, _ = submitted_batch(client)
    barrier, results = threading.Barrier(3), []

    def worker():
        try:
            with app.test_request_context():
                barrier.wait(timeout=10)
                results.append(passport_module.issue_passport(maker["id"], maker["id"], batch["id"]))
        except CatalogError as exc:
            results.append(exc.message)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    issued = [r for r in results if r.startswith("DPP-")]
    assert len(results) == 3 and len(issued) == 1
    assert count(app, "digital_product_passports") == 1


@pytest.mark.parametrize("expiry, message", [
    ("2000-01-01", "after the manufacturing date"),
    ("31-12-2030", "YYYY-MM-DD"),
])
def test_invalid_expiry_dates(app, client, maker, expiry, message):
    batch, _, _ = submitted_batch(client)
    body = issue(client, batch, expected=400, expiry_date=expiry)
    assert message in body["error"]["fields"]["expiry_date"]
    assert count(app, "digital_product_passports") == 0


def test_revoking_a_passport(app, client, maker):
    _, _, passport = passed_passport(client)
    code = passport["passport_code"]
    assert client.post(f"/api/passports/{code}/revoke", json={"reason": " "}).status_code == 400
    data = client.post(f"/api/passports/{code}/revoke",
                       json={"reason": "Recalled after customer complaint"}).get_json()["data"]
    assert data["status"] == "REVOKED" and data["validity"] == "REVOKED"
    assert client.post(f"/api/passports/{code}/revoke", json={"reason": "again"}).status_code == 409
    public = client.get(f"/verify/{passport['verify_token']}").get_data(as_text=True)
    assert "Revoked: not valid" in public and "Recalled after customer complaint" in public


# =========================================================================================
# TEST 7: scanning the QR code opens the public verification page
# =========================================================================================
def test_public_verification_page(app, client, maker):
    batch, _, passport = passed_passport(client)
    visitor = app.test_client()  # not signed in
    page = visitor.get(f"/verify/{passport['verify_token']}")
    html = page.get_data(as_text=True)
    assert page.status_code == 200
    # Stage 5: the QR opens simple batch information (no test result table).
    for text in ("Genuine and valid", passport["passport_code"], "Premium Interior Emulsion",
                 "PIE-001", batch["batch_code"], "ABC Paint Industries", "Manufacturing date",
                 "Quantity produced", "Quality approved"):
        assert text in html, text
    # Costs, suppliers and the recipe stay private.
    for secret in ("₹", "Titanium Dioxide", "RM-TIO2", "Supplier"):
        assert secret not in html, secret
    assert q1(app, "SELECT verification_count FROM digital_product_passports")["verification_count"] == 1

    missing = visitor.get("/verify/" + "0" * 32)
    assert missing.status_code == 404 and b"No passport found" in missing.data
    assert visitor.get("/verify/not-a-token").status_code == 404

    with app.app_context():
        db.execute("UPDATE digital_product_passports SET manufacturing_date = %s, "
                   "expiry_date = %s", (date.today() - timedelta(days=400),
                                        date.today() - timedelta(days=1)))
    assert b"Genuine, but expired" in visitor.get(f"/verify/{passport['verify_token']}").data


# =========================================================================================
# TEST 8: distributors and dealers
# =========================================================================================
@pytest.mark.parametrize("role, page", [("DISTRIBUTOR", "/distributor/paint-passport"),
                                        ("DEALER", "/dealer/paint-passport")])
def test_distributors_and_dealers_can_verify_passports(app, actions, client, maker, role, page):
    batch, _, passport = passed_passport(client)
    code = passport["passport_code"]
    viewer = app.test_client()
    _sign_in(actions, role, f"{role.lower()}@example.com", client=viewer)

    listing = viewer.get(page)
    assert listing.status_code == 200 and code.encode() in listing.data
    found = viewer.get(f"{page}?code={code.lower()}")
    assert found.status_code == 302 and found.headers["Location"].endswith(f"/passports/{code}")
    scanned = viewer.get(page, query_string={"code": passport["verify_url"]})
    assert scanned.status_code == 302 and scanned.headers["Location"].endswith(f"/passports/{code}")
    unknown = viewer.get(f"{page}?code=DPP-999-99999")
    assert unknown.status_code == 404 and b"may not be genuine" in unknown.data

    html = viewer.get(f"/passports/{code}").get_data(as_text=True)
    for text in ("Genuine and valid", batch["batch_code"], "ABC Paint Industries",
                 "Quality approved", "Read-only"):
        assert text in html, text
    assert "Revoke passport" not in html and "verify/" not in html

    data = viewer.get(f"/api/passports/{code}").get_json()["data"]
    assert data["quality_status"] == "PASSED" and "verify_token" not in data
    assert len(data["quality_results"]) == 5
    assert viewer.get(f"/api/passports/lookup?code={code}").status_code == 200
    assert viewer.get("/api/passports/lookup?code=DPP-1-1").status_code == 404
    assert [p["passport_code"] for p in viewer.get("/api/passports").get_json()["data"]] == [code]
    # The QR image (it holds the secret link) is for the issuer only.
    assert viewer.get(f"/manufacturer/passports/{code}/qr.svg").status_code == 403

    # Revoked passports drop out of their list but still verify as revoked.
    client.post(f"/api/passports/{code}/revoke", json={"reason": "Recall"})
    assert viewer.get("/api/passports").get_json()["data"] == []
    assert viewer.get(f"/api/passports/{code}").get_json()["data"]["status"] == "REVOKED"


@pytest.mark.parametrize("role, page", [("DISTRIBUTOR", "/distributor/paint-passport"),
                                        ("DEALER", "/dealer/paint-passport")])
def test_scanner_uses_the_cross_browser_qr_decoder(app, actions, client, maker, role, page):
    """Chrome and Edge on Windows have no BarcodeDetector, so the page must load
    jsQR (pinned, with an integrity hash) and accept PNG, JPG and SVG pictures."""
    _, _, passport = passed_passport(client)
    viewer = app.test_client()
    _sign_in(actions, role, f"{role.lower()}@example.com", client=viewer)
    html = viewer.get(page).get_data(as_text=True)
    assert 'src="https://cdn.jsdelivr.net/npm/jsqr@1.4.0/dist/jsQR.js"' in html
    assert 'integrity="sha384-' in html and 'accept="image/*,.svg"' in html
    assert html.index("jsQR.js") < html.index("js/quality.js")  # decoder loads first
    # Every form a scanned code may take finds the passport.
    code, token = passport["passport_code"], passport["verify_token"]
    for scanned in (passport["verify_url"], f"https://coatwise.example/verify/{token}?ref=label",
                    f"http://192.168.1.5:5000/verify/{token}/", token, code.lower()):
        response = viewer.get(page, query_string={"code": scanned})
        assert response.status_code == 302, scanned
        assert response.headers["Location"].endswith(f"/passports/{code}"), scanned


# =========================================================================================
# TEST 9: who may change quality records
# =========================================================================================
@pytest.mark.parametrize("role", ["DISTRIBUTOR", "DEALER"])
def test_distributors_and_dealers_cannot_modify_quality_records(app, actions, client, maker, role):
    batch, test, params = submitted_batch(client)
    other = app.test_client()
    _sign_in(actions, role, f"{role.lower()}@example.com", client=other)

    writes = [
        other.post("/api/quality/parameters", json={"parameter_name": "X", "parameter_code": "X",
                                                     "min_value": 1}),
        other.put(f"/api/quality/parameters/{params['visc']['id']}", json={"max_value": 1}),
        other.delete(f"/api/quality/parameters/{params['visc']['id']}"),
        other.post(f"/api/quality/batches/{batch['id']}/tests", json={}),
        other.put(f"/api/quality/tests/{test['id']}/results", json={"results": []}),
        other.post(f"/api/quality/tests/{test['id']}/submit", json={}),
        other.post("/api/passports", json={"batch_id": batch["id"]}),
    ]
    assert [r.status_code for r in writes] == [403] * len(writes)
    for path in ("/api/quality/tests", f"/api/quality/tests/{test['id']}", "/api/quality/batches",
                 "/api/quality/parameters", "/api/quality/stats"):
        assert other.get(path).status_code == 403, path
    for path in ("/manufacturer/quality-control", "/manufacturer/quality-control/batches",
                 f"/manufacturer/quality-control/tests/{test['id']}", "/manufacturer/passports",
                 "/admin/quality"):
        assert other.get(path).status_code == 403, path
    assert other.post(f"/manufacturer/quality-control/batches/{batch['id']}/start").status_code == 403
    assert other.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]}).status_code == 403
    assert q1(app, "SELECT status FROM quality_tests")["status"] == "PASSED"
    assert count(app, "digital_product_passports") == 0


def test_manufacturers_cannot_reach_each_others_quality_records(app, client, maker, rival):
    batch, test, params = submitted_batch(client)
    code = issue(client, batch)["passport_code"]
    other, _ = rival

    assert other.get(f"/api/quality/tests/{test['id']}").status_code == 404
    assert other.put(f"/api/quality/tests/{test['id']}/results", json={"results": []}).status_code == 404
    assert other.get(f"/api/quality/parameters/{params['visc']['id']}").status_code == 404
    assert other.put(f"/api/quality/parameters/{params['visc']['id']}", json={}).status_code == 404
    assert other.post(f"/api/quality/batches/{batch['id']}/tests", json={}).status_code == 404
    assert other.post("/api/passports", json={"batch_id": batch["id"]}).status_code == 404
    assert other.post(f"/api/passports/{code}/revoke", json={"reason": "x"}).status_code == 404
    assert other.get(f"/manufacturer/quality-control/tests/{test['id']}").status_code == 404
    assert other.get(f"/manufacturer/passports/{code}").status_code == 404
    assert other.get(f"/manufacturer/passports/{code}/qr.svg").status_code == 404
    assert other.get("/api/quality/batches").get_json()["data"] == []
    # Like everyone, another manufacturer may read the passport itself, without its secret link.
    assert "verify_token" not in other.get(f"/api/passports/{code}").get_json()["data"]
    assert q1(app, "SELECT status FROM digital_product_passports")["status"] == "ACTIVE"


def test_admin_has_read_only_access(app, actions, client, maker):
    batch, test, _ = submitted_batch(client)
    code = issue(client, batch)["passport_code"]
    admin = app.test_client()
    actions.create_admin()
    assert actions.login(ADMIN_EMAIL, "ADMIN", client=admin).status_code == 302

    stats = admin.get("/api/quality/stats").get_json()["data"]
    assert (stats["tested"], stats["passed"], stats["passports"]) == (1, 1, 1)
    assert admin.get(f"/api/quality/tests/{test['id']}").status_code == 200
    assert admin.get("/api/quality/tests").status_code == 400  # needs ?manufacturer_id=
    assert len(admin.get(f"/api/quality/tests?manufacturer_id={maker['id']}").get_json()["data"]) == 1
    assert "verify_url" in admin.get(f"/api/passports/{code}").get_json()["data"]

    html = admin.get("/admin/quality").get_data(as_text=True)
    for text in ("Batches Tested", "Passed Batches", "Failed Batches", "Product Passports",
                 "Quality test passed", "Passport issued", code, "ABC Paint Industries"):
        assert text in html, text
    detail = admin.get(f"/admin/quality/tests/{test['id']}").get_data(as_text=True)
    assert "Read-only view" in detail and "Approve batch" not in detail
    assert admin.get(f"/passports/{code}").status_code == 200
    assert admin.get(f"/manufacturer/passports/{code}/qr.svg").status_code == 200
    # The admin quality page left the menu but still opens, read-only.
    assert admin.get("/admin/quality").status_code == 200

    writes = [admin.post("/api/quality/parameters", json={}),
              admin.post(f"/api/quality/tests/{test['id']}/submit", json={}),
              admin.post("/api/passports", json={"batch_id": batch["id"]}),
              admin.post(f"/api/passports/{code}/revoke", json={"reason": "x"})]
    assert [r.status_code for r in writes] == [403] * 4
    assert admin.get("/manufacturer/quality-control").status_code == 403


@pytest.mark.parametrize("path", ["/api/quality/parameters", "/api/quality/tests",
                                  "/api/quality/batches", "/api/quality/stats", "/api/passports",
                                  "/api/passports/DPP-001-00001", "/api/passports/lookup?code=x"])
def test_anonymous_api_callers_get_401(client, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/manufacturer/quality-control", "/manufacturer/quality-control/tests",
                                  "/manufacturer/passports", "/distributor/paint-passport",
                                  "/dealer/paint-passport", "/passports/DPP-001-00001",
                                  "/admin/quality"])
def test_anonymous_visitors_are_sent_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302 and "/login" in response.headers["Location"]


# =========================================================================================
# Pages (manufacturer)
# =========================================================================================
def test_quality_workflow_through_the_pages(app, client, maker):
    form = client.get("/manufacturer/quality-control/parameters/new?suggest=VISC")
    assert form.status_code == 200 and b'value="VISC"' in form.data
    created = client.post("/manufacturer/quality-control/parameters/new", data={
        "parameter_name": "Viscosity", "parameter_code": "VISC", "unit": "KU",
        "value_type": "NUMERIC", "min_value": "90", "max_value": "110", "is_mandatory": "1",
        "status": "ACTIVE"}, follow_redirects=True)
    assert b"Quality parameter Viscosity has been added" in created.data
    bad = client.post("/manufacturer/quality-control/parameters/new", data={
        "parameter_name": "Density", "parameter_code": "DENS", "value_type": "NUMERIC",
        "status": "ACTIVE"})
    assert bad.status_code == 400 and b"Set a minimum, a maximum or both" in bad.data

    _, _, batch = completed_batch(client)
    started = client.post(f"/manufacturer/quality-control/batches/{batch['id']}/start")
    assert started.status_code == 302
    test_url = started.headers["Location"]
    page = client.get(test_url).get_data(as_text=True)
    assert "Viscosity" in page and "90 – 110 KU" in page
    assert "Approve batch" in page and "Reject batch" in page
    test_id = int(test_url.rsplit("/", 1)[1])
    param_id = q1(app, "SELECT id FROM quality_parameters")["id"]

    invalid = client.post(test_url, data={"action": "save", f"value_{param_id}": "abc",
                                          "tested_by_name": "Ravi", "test_date": date.today().isoformat()})
    assert invalid.status_code == 400 and b"must be a number" in invalid.data
    saved = client.post(test_url, data={"action": "save", f"value_{param_id}": "104",
                                        "tested_by_name": "Ravi", "test_date": date.today().isoformat()},
                        follow_redirects=True)
    assert b"have been saved" in saved.data and b"Within limits" in saved.data
    done = client.post(test_url, data={"action": "approve", f"value_{param_id}": "104",
                                       "tested_by_name": "Ravi", "test_date": date.today().isoformat(),
                                       "remarks": "OK"}, follow_redirects=True)
    assert b"Quality Approved" in done.data and b"Pack this batch" in done.data
    assert b"Issue passport" not in done.data  # not before the paint is packed

    refused = client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]},
                          follow_redirects=True)
    assert b"has not been packed yet" in refused.data
    pack(client, batch)
    assert b"Issue passport" in client.get(test_url).data

    issued = client.post("/manufacturer/passports/issue", data={"batch_id": batch["id"]},
                         follow_redirects=True)
    html = issued.get_data(as_text=True)
    assert "has been issued" in html and "qr.svg" in html and "/verify/" in html
    assert q1(app, "SELECT status FROM quality_tests WHERE id = %s", (test_id,))["status"] == "PASSED"

    for path in ("/manufacturer/quality-control", "/manufacturer/quality-control/batches?status=PASSED",
                 "/manufacturer/quality-control/tests?q=QT&status=PASSED",
                 "/manufacturer/quality-control/parameters", "/manufacturer/passports"):
        assert client.get(path).status_code == 200, path
    history = client.get("/manufacturer/quality-control/tests?q=Ravi").get_data(as_text=True)
    assert batch["batch_code"] in history
    assert batch["batch_code"] not in client.get(
        "/manufacturer/quality-control/tests?status=FAILED").get_data(as_text=True)


def test_navigation_links_reach_the_new_modules(app, actions, client, maker):
    html = client.get("/dashboard/manufacturer").get_data(as_text=True)
    assert 'href="/manufacturer/passports"' in html and "QR Paint Passport" in html
    # Quality approval is a sub-link of the QR Paint Passport module.
    assert 'href="/manufacturer/quality-control"' in client.get(
        "/manufacturer/passports").get_data(as_text=True)
    for role, path in (("DISTRIBUTOR", "/distributor/paint-passport"),
                       ("DEALER", "/dealer/paint-passport")):
        other = app.test_client()
        _sign_in(actions, role, f"{role.lower()}@example.com", client=other)
        assert f'href="{path}"' in other.get(f"/dashboard/{role.lower()}").get_data(as_text=True)


# =========================================================================================
# Database rules
# =========================================================================================
def test_foreign_keys_and_checks(app, client, maker, rival):
    batch, test, params = submitted_batch(client)
    _, other = rival
    with app.app_context():
        with pytest.raises(pymysql.err.IntegrityError):  # no such batch
            db.execute("INSERT INTO quality_tests (manufacturer_id, test_number, test_code, batch_id, "
                       "product_id, test_date, tested_by_name) VALUES (%s, 9, 'QT-X', 999999, %s, "
                       "CURDATE(), 'x')", (maker["id"], batch["product_id"]))
        with pytest.raises(pymysql.err.IntegrityError):  # batch of another manufacturer
            db.execute("INSERT INTO quality_tests (manufacturer_id, test_number, test_code, batch_id, "
                       "product_id, test_date, tested_by_name) VALUES (%s, 9, 'QT-Y', %s, %s, "
                       "CURDATE(), 'x')", (other["id"], batch["id"], batch["product_id"]))
        with pytest.raises(pymysql.err.OperationalError):  # CHECK: minimum above maximum
            db.execute("INSERT INTO quality_parameters (manufacturer_id, parameter_code, "
                       "parameter_name, min_value, max_value) VALUES (%s, 'BAD', 'Bad', 5, 1)",
                       (maker["id"],))
        with pytest.raises(pymysql.err.OperationalError):  # CHECK: final status needs submitted_at
            db.execute("UPDATE quality_tests SET submitted_at = NULL WHERE id = %s", (test["id"],))
        with pytest.raises(pymysql.err.IntegrityError):  # a parameter used by a test
            db.execute("DELETE FROM quality_parameters WHERE id = %s", (params["visc"]["id"],))
        with pytest.raises(pymysql.err.IntegrityError):  # a tested batch
            db.execute("DELETE FROM production_batches WHERE id = %s", (batch["id"],))
    assert count(app, "quality_tests") == 1 and count(app, "quality_test_results") == 5


def test_failed_start_rolls_back_completely(app, client, maker, monkeypatch):
    standard_parameters(client)
    _, _, batch = completed_batch(client)
    original = quality_module._snapshot
    calls = []

    def failing(row, line_no):
        calls.append(line_no)
        if line_no == 3:
            raise RuntimeError("simulated failure while copying parameters")
        return original(row, line_no)

    monkeypatch.setattr(quality_module, "_snapshot", failing)
    with app.test_request_context():
        with pytest.raises(RuntimeError):
            quality_module.start_test(maker["id"], maker["id"], batch["id"])
    assert calls == [1, 2, 3]
    assert count(app, "quality_tests") == 0 and count(app, "quality_test_results") == 0


def test_failed_passport_issue_rolls_back(app, client, maker, monkeypatch):
    batch, _, _ = submitted_batch(client)
    monkeypatch.setattr(passport_module.secrets, "token_hex",
                        lambda n: (_ for _ in ()).throw(RuntimeError("simulated")))
    with app.test_request_context():
        with pytest.raises(RuntimeError):
            passport_module.issue_passport(maker["id"], maker["id"], batch["id"])
    assert count(app, "digital_product_passports") == 0
    monkeypatch.undo()
    assert issue(client, batch)["passport_code"].endswith("-00001")


# =========================================================================================
# TEST 10: everything is stored in MySQL and survives a restart
# =========================================================================================
def test_records_survive_an_application_restart(app, actions, client, maker):
    batch, test, _ = submitted_batch(client)
    passport = issue(client, batch)

    restarted = create_app({"TESTING": True, "SECRET_KEY": "another-key", "DB_NAME": TEST_DB_NAME,
                            "WTF_CSRF_ENABLED": False, "MAIL_SERVER": "", "APP_BASE_URL": ""})
    fresh = restarted.test_client()
    assert fresh.post("/login", data={"email": maker["email"], "password": PASSWORD,
                                      "role": "MANUFACTURER"}).status_code == 302
    data = fresh.get(f"/api/quality/tests/{test['id']}").get_json()["data"]
    assert data["status"] == "PASSED" and len(data["results"]) == 5
    assert data["test_code"] == test["test_code"]
    again = fresh.get(f"/api/passports/{passport['passport_code']}").get_json()["data"]
    assert again["verify_token"] == passport["verify_token"] and again["status"] == "ACTIVE"
    assert restarted.test_client().get(f"/verify/{passport['verify_token']}").status_code == 200
    rows = qall(app, "SELECT parameter_code, outcome FROM quality_test_results ORDER BY line_no")
    assert len(rows) == 5 and all(r["outcome"] == "PASS" for r in rows)

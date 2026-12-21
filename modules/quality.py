"""Phase 5 - Quality Control.

Quality parameters
  Each manufacturer defines its own test parameters (viscosity, density, pH,
  drying time, ...). A NUMERIC parameter has a minimum, a maximum or both; a
  PASS_FAIL parameter (colour consistency, finish quality, ...) is judged by
  the tester. A parameter applies to every product, or to one product only; a
  product-specific parameter overrides a general one with the same code.

Quality tests
  Only a COMPLETED production batch can be tested, and each batch has one
  test. Its quality status is
    PENDING      completed, testing not started (no test row yet)
    IN_PROGRESS  testing started; results can be saved and changed
    PASSED       Quality Approved: every mandatory parameter within its limits
    FAILED       Quality Rejected: a mandatory parameter outside its limits, or
                 rejected by the manufacturer with a reason
  A completed batch is "Pending Quality Test" until its test is approved or
  rejected. Only an approved batch can be packed, sold, delivered or given a
  QR Paint Passport.
  Starting a test copies the parameters that apply (with their limits) into
  the test, so a later change to a parameter never alters a recorded result.
  Each value is checked against its limits as it is saved; submitting fixes
  the final result, and a submitted test can no longer be changed.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import pymysql
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules import products
from modules.catalog_common import (
    RECORD_STATUSES,
    STATUS_ACTIVE,
    CatalogError,
    Validator,
    is_duplicate_key,
    like_pattern,
    owner_id,
    search_text,
    status_filter,
)
from modules.role_management import ROLE_MANUFACTURER, role_required

quality_bp = Blueprint("quality", __name__, url_prefix="/manufacturer/quality-control")

# --- Statuses --------------------------------------------------------------------------
PENDING, IN_PROGRESS, PASSED, FAILED = "PENDING", "IN_PROGRESS", "PASSED", "FAILED"
QC_STATUSES = (PENDING, IN_PROGRESS, PASSED, FAILED)
QC_LABELS = {PENDING: "Pending Quality Test", IN_PROGRESS: "Testing in progress",
             PASSED: "Quality Approved", FAILED: "Quality Rejected"}
APPROVE, REJECT = "APPROVE", "REJECT"
FINAL = (PASSED, FAILED)

NUMERIC, PASS_FAIL = "NUMERIC", "PASS_FAIL"
VALUE_TYPES = {NUMERIC: "Numeric (with limits)", PASS_FAIL: "Pass / fail (judged by the tester)"}
PASS, FAIL = "PASS", "FAIL"

VALUE_PLACES = Decimal("0.0001")
MAX_VALUE = Decimal("9999999999.9999")  # DECIMAL(14, 4)
REMARKS_MAX = 2000
OBSERVATION_MAX = 255

# Common paint tests, offered as a starting point in the parameter form. They
# are suggestions only: nothing is stored until the manufacturer saves one with
# its own limits.
SUGGESTED_PARAMETERS = (
    {"parameter_name": "Viscosity", "parameter_code": "VISC", "unit": "KU", "value_type": NUMERIC,
     "test_method": "Stormer viscometer, 25 °C"},
    {"parameter_name": "Density", "parameter_code": "DENS", "unit": "g/ml", "value_type": NUMERIC,
     "test_method": "Weight-per-litre cup"},
    {"parameter_name": "pH Value", "parameter_code": "PH", "unit": "pH", "value_type": NUMERIC,
     "test_method": "pH meter"},
    {"parameter_name": "Drying Time (touch dry)", "parameter_code": "DRY", "unit": "min",
     "value_type": NUMERIC, "test_method": "Touch-dry test"},
    {"parameter_name": "Coverage", "parameter_code": "COVER", "unit": "m²/L", "value_type": NUMERIC,
     "test_method": "Spreading rate"},
    {"parameter_name": "Colour Consistency", "parameter_code": "COLOUR", "unit": "",
     "value_type": PASS_FAIL, "test_method": "Visual match against the standard panel"},
    {"parameter_name": "Adhesion", "parameter_code": "ADH", "unit": "rating", "value_type": NUMERIC,
     "test_method": "Cross-hatch tape test (0-5)"},
    {"parameter_name": "Finish Quality", "parameter_code": "FINISH", "unit": "",
     "value_type": PASS_FAIL, "test_method": "Visual inspection of the dried film"},
)


def test_code(manufacturer_id, number):
    """Unique test ID, e.g. QT-007-00003 (manufacturer 7, its 3rd test)."""
    return f"QT-{manufacturer_id:03d}-{number:05d}"


def _as_int(value):
    text = str(value if value is not None else "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else None


def parse_measure(value, label):
    """A measured value or limit: may be negative, at most 4 decimal places.

    Returns (Decimal or None, error message or None); blank gives (None, None).
    """
    if isinstance(value, bool):
        return None, f"{label} must be a number."
    text = "" if value is None else str(value).strip()
    if not text:
        return None, None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, f"{label} must be a number."
    if not number.is_finite():
        return None, f"{label} must be a number."
    if number != number.quantize(VALUE_PLACES, rounding=ROUND_HALF_UP):
        return None, f"{label} may have at most 4 decimal places."
    if abs(number) > MAX_VALUE:
        return None, f"{label} is too large."
    return number.quantize(VALUE_PLACES), None


def fmt_measure(value):
    """Decimal('8.5000') -> '8.5'."""
    if value is None:
        return ""
    text = f"{Decimal(value):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def limits_text(row):
    """'90 – 110 KU', '≥ 8 m²/L', '≤ 60 min' or 'Pass / fail'."""
    if row["value_type"] == PASS_FAIL:
        return "Pass / fail"
    unit = f" {row['unit']}" if row.get("unit") else ""
    low, high = row["min_value"], row["max_value"]
    if low is not None and high is not None:
        return f"{fmt_measure(low)} – {fmt_measure(high)}{unit}"
    if low is not None:
        return f"≥ {fmt_measure(low)}{unit}"
    if high is not None:
        return f"≤ {fmt_measure(high)}{unit}"
    return "No limit set"


def evaluate(row, numeric_value=None, pass_fail_value=None):
    """PASS or FAIL for one recorded value, or None when nothing is recorded."""
    if row["value_type"] == PASS_FAIL:
        return pass_fail_value
    if numeric_value is None:
        return None
    low, high = row["min_value"], row["max_value"]
    if low is not None and numeric_value < Decimal(low):
        return FAIL
    if high is not None and numeric_value > Decimal(high):
        return FAIL
    return PASS


# =========================================================================================
# Quality parameters
# =========================================================================================
def validate_parameter(source, manufacturer_id):
    v = Validator(source)
    v.text("parameter_name", "Parameter name", 100)
    v.code("parameter_code", "Parameter code")
    v.text("unit", "Unit", 20, required=False)
    v.text("test_method", "Test method", 150, required=False)
    v.status()

    value_type = v.raw("value_type").upper() or NUMERIC
    if value_type not in VALUE_TYPES:
        v.error("value_type", "Choose numeric or pass / fail.")
    v.data["value_type"] = value_type

    mandatory = source.get("is_mandatory")
    v.data["is_mandatory"] = 1 if mandatory in (True, 1, "1", "on", "true", "yes") else 0

    product_id = None
    raw_product = v.raw("product_id")
    if raw_product:
        product_id = _as_int(raw_product)
        if not product_id or products.get_product(manufacturer_id, product_id) is None:
            v.error("product_id", "Choose one of your products, or leave empty for all products.")
    v.data["product_id"] = product_id

    low, problem = parse_measure(source.get("min_value"), "Minimum value")
    if problem:
        v.error("min_value", problem)
    high, problem = parse_measure(source.get("max_value"), "Maximum value")
    if problem:
        v.error("max_value", problem)
    if value_type == NUMERIC:
        if low is None and high is None and not ("min_value" in v.errors or "max_value" in v.errors):
            v.error("min_value", "Set a minimum, a maximum or both for a numeric parameter.")
        elif low is not None and high is not None and low > high:
            v.error("max_value", "The maximum must not be lower than the minimum.")
    else:
        low = high = None  # pass / fail parameters have no limits
    v.data.update(min_value=low, max_value=high)
    return v


PARAMETER_FIELDS = ("product_id", "parameter_code", "parameter_name", "unit", "value_type",
                    "min_value", "max_value", "is_mandatory", "test_method", "status")


def _duplicate_parameter(exc, data):
    if is_duplicate_key(exc):
        scope = "this product" if data["product_id"] else "all products"
        raise CatalogError(f"A parameter with code {data['parameter_code']} already exists "
                           f"for {scope}.", field="parameter_code") from exc
    raise exc


def create_parameter(manufacturer_id, data):
    try:
        _, parameter_id = execute(
            "INSERT INTO quality_parameters (manufacturer_id, "
            + ", ".join(PARAMETER_FIELDS) + ") VALUES (%s" + ", %s" * len(PARAMETER_FIELDS) + ")",
            (manufacturer_id, *[data[f] for f in PARAMETER_FIELDS]),
        )
    except pymysql.err.IntegrityError as exc:
        _duplicate_parameter(exc, data)
    return parameter_id


def update_parameter(manufacturer_id, parameter_id, data):
    """Change a parameter. Tests already started keep the copy they took."""
    try:
        affected, _ = execute(
            "UPDATE quality_parameters SET " + ", ".join(f"{f} = %s" for f in PARAMETER_FIELDS)
            + " WHERE id = %s AND manufacturer_id = %s",
            (*[data[f] for f in PARAMETER_FIELDS], parameter_id, manufacturer_id),
        )
    except pymysql.err.IntegrityError as exc:
        _duplicate_parameter(exc, data)
    return affected


def delete_parameter(manufacturer_id, parameter_id):
    used = query_one(
        "SELECT COUNT(*) AS n FROM quality_test_results WHERE parameter_id = %s "
        "AND manufacturer_id = %s", (parameter_id, manufacturer_id),
    )["n"]
    if used:
        raise CatalogError(f"This parameter has been used in {used} quality test"
                           f"{'s' if used != 1 else ''} and cannot be deleted. Deactivate it instead.")
    try:
        execute("DELETE FROM quality_parameters WHERE id = %s AND manufacturer_id = %s",
                (parameter_id, manufacturer_id))
    except pymysql.err.IntegrityError as exc:
        raise CatalogError("This parameter is used by a quality test and cannot be deleted.") from exc


PARAMETER_COLUMNS = (
    "q.*, p.product_name, p.product_code, "
    "(SELECT COUNT(*) FROM quality_test_results r WHERE r.parameter_id = q.id) AS times_used"
)


def _decorate_parameter(row):
    if row is not None:
        row["limits"] = limits_text(row)
    return row


def get_parameter(manufacturer_id, parameter_id):
    return _decorate_parameter(query_one(
        f"SELECT {PARAMETER_COLUMNS} FROM quality_parameters q "
        "LEFT JOIN products p ON p.id = q.product_id WHERE q.id = %s AND q.manufacturer_id = %s",
        (parameter_id, manufacturer_id),
    ))


def list_parameters(manufacturer_id, q="", status="", product_id=None):
    sql = (f"SELECT {PARAMETER_COLUMNS} FROM quality_parameters q "
           "LEFT JOIN products p ON p.id = q.product_id WHERE q.manufacturer_id = %s")
    params = [manufacturer_id]
    if q:
        sql += " AND (q.parameter_name LIKE %s OR q.parameter_code LIKE %s)"
        params.extend([like_pattern(q)] * 2)
    if status in RECORD_STATUSES:
        sql += " AND q.status = %s"
        params.append(status)
    if product_id == 0:
        sql += " AND q.product_id IS NULL"
    elif product_id:
        sql += " AND q.product_id = %s"
        params.append(product_id)
    sql += " ORDER BY q.product_id IS NOT NULL, p.product_name, q.parameter_name"
    return [_decorate_parameter(r) for r in query_all(sql, params)]


def applicable_parameters(manufacturer_id, product_id):
    """Active parameters for a product; a product-specific one overrides a
    general one with the same code."""
    rows = query_all(
        "SELECT * FROM quality_parameters WHERE manufacturer_id = %s AND status = %s "
        "AND (product_id IS NULL OR product_id = %s) "
        "ORDER BY product_id IS NULL, parameter_name, id",
        (manufacturer_id, STATUS_ACTIVE, product_id),
    )
    chosen = {}
    for row in rows:  # product-specific rows come first
        chosen.setdefault(row["parameter_code"], row)
    return sorted(chosen.values(), key=lambda r: (not r["is_mandatory"], r["parameter_name"]))


# =========================================================================================
# Quality tests
# =========================================================================================
TEST_COLUMNS = (
    "t.*, b.batch_code, b.actual_quantity, b.unit AS batch_unit, b.completed_at, "
    "b.planned_quantity, p.product_name, p.product_code, "
    "us.full_name AS started_by_name, ub.full_name AS submitted_by_name, "
    "d.passport_code, d.status AS passport_status"
)
TEST_FROM = (
    "FROM quality_tests t JOIN production_batches b ON b.id = t.batch_id "
    "JOIN products p ON p.id = t.product_id "
    "LEFT JOIN users us ON us.id = t.started_by LEFT JOIN users ub ON ub.id = t.submitted_by "
    "LEFT JOIN digital_product_passports d ON d.quality_test_id = t.id"
)


def _decorate_test(row):
    if row is not None:
        row["status_label"] = QC_LABELS[row["status"]]
        row["final"] = row["status"] in FINAL
    return row


def get_test(manufacturer_id, test_id):
    return _decorate_test(query_one(
        f"SELECT {TEST_COLUMNS} {TEST_FROM} WHERE t.id = %s AND t.manufacturer_id = %s",
        (test_id, manufacturer_id),
    ))


def test_for_batch(manufacturer_id, batch_id):
    return _decorate_test(query_one(
        f"SELECT {TEST_COLUMNS} {TEST_FROM} WHERE t.batch_id = %s AND t.manufacturer_id = %s",
        (batch_id, manufacturer_id),
    ))


def results(test_id):
    rows = query_all(
        "SELECT * FROM quality_test_results WHERE test_id = %s ORDER BY line_no", (test_id,)
    )
    for row in rows:
        row["limits"] = limits_text(row)
        row["recorded"] = (row["numeric_value"] if row["value_type"] == NUMERIC
                           else row["pass_fail_value"])
    return rows


def summary(rows):
    """Counts of a test's results, used on the test page and the API."""
    mandatory = [r for r in rows if r["is_mandatory"]]
    return {
        "parameters": len(rows),
        "mandatory": len(mandatory),
        "recorded": sum(1 for r in rows if r["outcome"] is not None),
        "mandatory_missing": [r["parameter_name"] for r in mandatory if r["outcome"] is None],
        "failed_mandatory": [r["parameter_name"] for r in mandatory if r["outcome"] == FAIL],
        "failed_optional": [r["parameter_name"] for r in rows
                            if not r["is_mandatory"] and r["outcome"] == FAIL],
    }


def list_tests(manufacturer_id, q="", status="", date_from=None, date_to=None, product_id=None):
    sql = f"SELECT {TEST_COLUMNS} {TEST_FROM} WHERE t.manufacturer_id = %s"
    params = [manufacturer_id]
    if q:
        sql += (" AND (t.test_code LIKE %s OR b.batch_code LIKE %s OR p.product_name LIKE %s "
                "OR p.product_code LIKE %s OR t.tested_by_name LIKE %s)")
        params.extend([like_pattern(q)] * 5)
    if status in (IN_PROGRESS, PASSED, FAILED):
        sql += " AND t.status = %s"
        params.append(status)
    if date_from:
        sql += " AND t.test_date >= %s"
        params.append(date_from)
    if date_to:
        sql += " AND t.test_date <= %s"
        params.append(date_to)
    if product_id:
        sql += " AND t.product_id = %s"
        params.append(product_id)
    sql += " ORDER BY t.test_date DESC, t.id DESC"
    return [_decorate_test(r) for r in query_all(sql, params)]


def qc_batches(manufacturer_id, q="", qc_status="", product_id=None):
    """Completed production batches with their quality status (PENDING when
    testing has not started) and passport, newest first."""
    sql = (
        "SELECT b.id, b.batch_code, b.actual_quantity, b.unit, b.completed_at, b.product_id, "
        "p.product_name, p.product_code, t.id AS test_id, t.test_code, t.test_date, "
        "COALESCE(t.status, 'PENDING') AS qc_status, d.passport_code, d.status AS passport_status "
        "FROM production_batches b JOIN products p ON p.id = b.product_id "
        "LEFT JOIN quality_tests t ON t.batch_id = b.id "
        "LEFT JOIN digital_product_passports d ON d.batch_id = b.id "
        "WHERE b.manufacturer_id = %s AND b.status = 'COMPLETED'"
    )
    params = [manufacturer_id]
    if q:
        sql += " AND (b.batch_code LIKE %s OR p.product_name LIKE %s OR p.product_code LIKE %s)"
        params.extend([like_pattern(q)] * 3)
    if qc_status in QC_STATUSES:
        sql += " AND COALESCE(t.status, 'PENDING') = %s"
        params.append(qc_status)
    if product_id:
        sql += " AND b.product_id = %s"
        params.append(product_id)
    sql += " ORDER BY b.completed_at DESC, b.id DESC"
    rows = query_all(sql, params)
    for row in rows:
        row["qc_label"] = QC_LABELS[row["qc_status"]]
    return rows


def _parse_test_date(value, completed_at):
    text = str(value or "").strip()
    if not text:
        return None, "Enter the test date."
    try:
        when = date.fromisoformat(text)
    except ValueError:
        return None, "Enter the test date as YYYY-MM-DD."
    if when > date.today():
        return None, "The test date cannot be in the future."
    if completed_at is not None and when < completed_at.date():
        return None, "The test date cannot be before the batch was completed."
    return when, None


def _lock_batch(manufacturer_id, batch_id):
    batch = query_one(
        "SELECT * FROM production_batches WHERE id = %s AND manufacturer_id = %s FOR UPDATE",
        (batch_id, manufacturer_id),
    )
    if batch is None:
        raise CatalogError("Production batch not found.", http_status=404)
    return batch


def _lock_test(manufacturer_id, test_id):
    test = query_one(
        "SELECT t.*, b.completed_at FROM quality_tests t "
        "JOIN production_batches b ON b.id = t.batch_id "
        "WHERE t.id = %s AND t.manufacturer_id = %s FOR UPDATE",
        (test_id, manufacturer_id),
    )
    if test is None:
        raise CatalogError("Quality test not found.", http_status=404)
    if test["status"] in FINAL:
        raise CatalogError(f"This test was submitted as {QC_LABELS[test['status']].lower()}. "
                           "Submitted results are final and cannot be changed.")
    return test


def _snapshot(row, line_no):
    return (row["id"], line_no, row["parameter_code"], row["parameter_name"], row["unit"],
            row["value_type"], row["min_value"], row["max_value"], row["is_mandatory"],
            row["test_method"])


def start_test(manufacturer_id, user_id, batch_id, tested_by_name=None, test_date=None):
    """Begin testing a completed batch: one test per batch, with a copy of the
    parameters that apply to its product."""
    with transaction():
        batch = _lock_batch(manufacturer_id, batch_id)
        if batch["status"] != "COMPLETED":
            raise CatalogError("Only a completed production batch can be quality tested.")
        if query_one("SELECT id FROM quality_tests WHERE batch_id = %s", (batch_id,)):
            raise CatalogError("This batch already has a quality test. Each batch is tested once.")
        parameters = applicable_parameters(manufacturer_id, batch["product_id"])
        if not any(p["is_mandatory"] for p in parameters):
            raise CatalogError(
                "No mandatory quality parameter applies to this product. Add at least one "
                "active mandatory parameter before testing.", field="parameters", http_status=400)
        name = str(tested_by_name or "").strip() or query_one(
            "SELECT full_name FROM users WHERE id = %s", (user_id,))["full_name"]
        if len(name) > 120:
            raise CatalogError("The tester's name must be at most 120 characters.",
                               field="tested_by_name", http_status=400)
        if test_date in (None, ""):
            test_date = date.today()
        else:
            test_date, problem = _parse_test_date(test_date, batch["completed_at"])
            if problem:
                raise CatalogError(problem, field="test_date", http_status=400)

        query_one("SELECT id FROM users WHERE id = %s FOR UPDATE", (manufacturer_id,))
        number = query_one(
            "SELECT COALESCE(MAX(test_number), 0) + 1 AS n FROM quality_tests "
            "WHERE manufacturer_id = %s", (manufacturer_id,),
        )["n"]
        try:
            _, test_id = execute(
                "INSERT INTO quality_tests (manufacturer_id, test_number, test_code, batch_id, "
                "product_id, status, test_date, tested_by_name, started_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (manufacturer_id, number, test_code(manufacturer_id, number), batch_id,
                 batch["product_id"], IN_PROGRESS, test_date, name, user_id),
            )
        except pymysql.err.IntegrityError as exc:
            if is_duplicate_key(exc):
                raise CatalogError("This batch already has a quality test.") from exc
            raise
        for line_no, row in enumerate(parameters, start=1):
            execute(
                "INSERT INTO quality_test_results (test_id, manufacturer_id, parameter_id, line_no, "
                "parameter_code, parameter_name, unit, value_type, min_value, max_value, "
                "is_mandatory, test_method) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (test_id, manufacturer_id, *_snapshot(row, line_no)),
            )
    return test_id


def refresh_parameters(manufacturer_id, user_id, test_id):
    """Bring a test in progress up to date with the current parameters, keeping
    the values already entered for parameters that still apply."""
    with transaction():
        test = _lock_test(manufacturer_id, test_id)
        current = {p["id"]: p for p in applicable_parameters(manufacturer_id, test["product_id"])}
        if not any(p["is_mandatory"] for p in current.values()):
            raise CatalogError("No mandatory quality parameter applies to this product any more. "
                               "Activate or add one first.", http_status=400)
        existing = {r["parameter_id"]: r for r in results(test_id)}
        for parameter_id in set(existing) - set(current):
            execute("DELETE FROM quality_test_results WHERE test_id = %s AND parameter_id = %s",
                    (test_id, parameter_id))
        for line_no, row in enumerate(current.values(), start=1):
            if row["id"] in existing:
                old = existing[row["id"]]
                numeric = old["numeric_value"] if row["value_type"] == NUMERIC else None
                verdict = old["pass_fail_value"] if row["value_type"] == PASS_FAIL else None
                execute(
                    "UPDATE quality_test_results SET line_no = %s, parameter_code = %s, "
                    "parameter_name = %s, unit = %s, value_type = %s, min_value = %s, "
                    "max_value = %s, is_mandatory = %s, test_method = %s, numeric_value = %s, "
                    "pass_fail_value = %s, outcome = %s WHERE id = %s",
                    (*_snapshot(row, line_no)[1:], numeric, verdict,
                     evaluate(row, numeric, verdict), old["id"]),
                )
            else:
                execute(
                    "INSERT INTO quality_test_results (test_id, manufacturer_id, parameter_id, "
                    "line_no, parameter_code, parameter_name, unit, value_type, min_value, "
                    "max_value, is_mandatory, test_method) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (test_id, manufacturer_id, *_snapshot(row, line_no)),
                )


def parse_results(entries, rows):
    """Check submitted values against the test's parameters.

    ``entries`` maps parameter_id -> {"value": ..., "observation": ...}.
    Returns ({parameter_id: (numeric, pass_fail, observation)}, {field: error}).
    A blank value is allowed here (not yet measured).
    """
    by_id = {r["parameter_id"]: r for r in rows}
    values, errors = {}, {}
    for parameter_id, entry in entries.items():
        row = by_id.get(parameter_id)
        field = f"value_{parameter_id}"
        if row is None:
            errors[field] = f"Parameter {parameter_id} is not part of this test."
            continue
        raw = entry.get("value")
        observation = str(entry.get("observation") or "").strip()
        if len(observation) > OBSERVATION_MAX:
            errors[f"observation_{parameter_id}"] = (
                f"{row['parameter_name']}: the observation must be at most "
                f"{OBSERVATION_MAX} characters.")
            continue
        numeric = verdict = None
        if row["value_type"] == NUMERIC:
            numeric, problem = parse_measure(raw, row["parameter_name"])
            if problem:
                errors[field] = problem
                continue
        else:
            text = str(raw if raw is not None else "").strip().upper()
            if text in ("PASS", "FAIL"):
                verdict = text
            elif text:
                errors[field] = f"{row['parameter_name']}: choose pass or fail."
                continue
        values[parameter_id] = (numeric, verdict, observation or None)
    return values, errors


def _validated_header(test, source):
    """Tester name, test date and remarks from a save or submit request."""
    errors, header = {}, {}
    if "tested_by_name" in source:
        name = str(source.get("tested_by_name") or "").strip()
        if not name:
            errors["tested_by_name"] = "Enter the name of the person who carried out the test."
        elif len(name) > 120:
            errors["tested_by_name"] = "The tester's name must be at most 120 characters."
        header["tested_by_name"] = name
    if "test_date" in source:
        when, problem = _parse_test_date(source.get("test_date"), test["completed_at"])
        if problem:
            errors["test_date"] = problem
        header["test_date"] = when
    if "remarks" in source:
        remarks = str(source.get("remarks") or "").strip()
        if len(remarks) > REMARKS_MAX:
            errors["remarks"] = f"Remarks must be at most {REMARKS_MAX} characters."
        header["remarks"] = remarks or None
    return header, errors


def save_results(manufacturer_id, user_id, test_id, entries, header=None, submit=False,
                 decision=None):
    """Record measured values (each is checked against its limits at once) and,
    with ``submit``, fix the final result. Returns the test's status.

    ``decision`` (with ``submit``): APPROVE is allowed only when every mandatory
    parameter is within its limits; REJECT needs remarks giving the reason. With
    no decision the result follows the limits (approved or rejected)."""
    if decision is not None:
        decision = str(decision).strip().upper()
        if decision not in (APPROVE, REJECT):
            raise CatalogError("decision must be APPROVE or REJECT.", field="decision",
                               http_status=400)
    with transaction():
        test = _lock_test(manufacturer_id, test_id)
        rows = results(test_id)
        values, errors = parse_results(entries, rows)
        fields, header_errors = _validated_header(test, header or {})
        errors.update(header_errors)
        if errors:
            raise ValidationFailed(errors)
        by_id = {r["parameter_id"]: r for r in rows}
        for parameter_id, (numeric, verdict, observation) in values.items():
            row = by_id[parameter_id]
            outcome = evaluate(row, numeric, verdict)
            row["outcome"] = outcome
            execute(
                "UPDATE quality_test_results SET numeric_value = %s, pass_fail_value = %s, "
                "outcome = %s, observation = %s WHERE id = %s",
                (numeric, verdict, outcome, observation, row["id"]),
            )
        if fields:
            execute(
                "UPDATE quality_tests SET " + ", ".join(f"{k} = %s" for k in fields)
                + " WHERE id = %s", (*fields.values(), test_id),
            )
        status = IN_PROGRESS
        if submit:
            counts = summary(rows)
            if counts["mandatory_missing"]:
                raise CatalogError(
                    "Record a value for every mandatory parameter before submitting: "
                    + ", ".join(counts["mandatory_missing"]) + ".",
                    field="results", http_status=400)
            status = FAILED if counts["failed_mandatory"] else PASSED
            if decision == APPROVE and status == FAILED:
                raise CatalogError(
                    "This batch cannot be approved: outside the acceptable limits - "
                    + ", ".join(counts["failed_mandatory"]) + ". Reject it instead.",
                    field="decision")
            if decision == REJECT:
                remarks = fields.get("remarks") if "remarks" in fields else test["remarks"]
                if not remarks:
                    raise CatalogError("Enter the reason for rejecting this batch in the remarks.",
                                       field="remarks", http_status=400)
                status = FAILED
            execute(
                "UPDATE quality_tests SET status = %s, submitted_by = %s, submitted_at = NOW() "
                "WHERE id = %s AND status = %s",
                (status, user_id, test_id, IN_PROGRESS),
            )
    return status


class ValidationFailed(CatalogError):
    """Several fields are invalid; ``errors`` maps each field to its message."""

    def __init__(self, errors):
        super().__init__("Validation failed.", http_status=400)
        self.errors = errors


# =========================================================================================
# Statistics
# =========================================================================================
def stats(manufacturer_id=None):
    """Quality dashboard figures for one manufacturer, or for all (Admin)."""
    where, params = "", []
    if manufacturer_id is not None:
        where, params = " AND b.manufacturer_id = %s", [manufacturer_id]
    row = query_one(
        "SELECT COUNT(*) AS completed, COALESCE(SUM(t.id IS NULL), 0) AS pending, "
        "COALESCE(SUM(t.status = 'IN_PROGRESS'), 0) AS in_progress, "
        "COALESCE(SUM(t.status = 'PASSED'), 0) AS passed, "
        "COALESCE(SUM(t.status = 'FAILED'), 0) AS failed "
        "FROM production_batches b LEFT JOIN quality_tests t ON t.batch_id = b.id "
        "WHERE b.status = 'COMPLETED'" + where, params,
    )
    data = {k: int(v) for k, v in row.items()}
    data["tested"] = data["passed"] + data["failed"]
    data["pass_rate"] = (
        (Decimal(data["passed"]) * 100 / data["tested"]).quantize(Decimal("0.1"))
        if data["tested"] else None
    )
    pwhere, pparams = "", []
    if manufacturer_id is not None:
        pwhere, pparams = " WHERE manufacturer_id = %s", [manufacturer_id]
    passports = query_one(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'ACTIVE'), 0) AS active "
        "FROM digital_product_passports" + pwhere, pparams,
    )
    data["passports"] = int(passports["total"])
    data["active_passports"] = int(passports["active"])
    data["awaiting_passport"] = int(query_one(
        "SELECT COUNT(*) AS n FROM quality_tests t LEFT JOIN digital_product_passports d "
        "ON d.quality_test_id = t.id WHERE t.status = 'PASSED' AND d.id IS NULL"
        + (" AND t.manufacturer_id = %s" if manufacturer_id is not None else ""), pparams,
    )["n"])
    if manufacturer_id is not None:
        data["parameters"] = int(query_one(
            "SELECT COUNT(*) AS n FROM quality_parameters WHERE manufacturer_id = %s "
            "AND status = 'ACTIVE'", (manufacturer_id,),
        )["n"])
    return data


def stat_tiles(data, link=True):
    """The quality dashboard tiles (shared by the manufacturer and Admin pages)."""
    def href(status):
        return url_for("quality.batches", status=status) if link else None

    rate = f"{data['pass_rate']}%" if data["pass_rate"] is not None else "—"
    return [
        {"label": "Batches Tested", "icon": "clipboard2-check", "value": data["tested"],
         "href": url_for("quality.history") if link else None,
         "note": "Tests submitted with a final result"},
        {"label": "Passed Batches", "icon": "patch-check", "value": data["passed"],
         "tone": "approved", "href": href(PASSED), "note": "Every mandatory parameter in limits"},
        {"label": "Failed Batches", "icon": "x-octagon", "value": data["failed"],
         "tone": "rejected" if data["failed"] else "", "href": href(FAILED),
         "note": "At least one mandatory parameter out of limits"},
        {"label": "Pending Tests", "icon": "hourglass-split",
         "value": data["pending"] + data["in_progress"],
         "tone": "pending" if data["pending"] + data["in_progress"] else "",
         "href": href(PENDING), "note": f"{data['pending']} not started, "
                                        f"{data['in_progress']} in progress"},
        {"label": "Quality Pass Rate", "icon": "graph-up", "value": rate,
         "note": "Passed ÷ tested batches"},
        {"label": "Product Passports", "icon": "qr-code", "value": data["passports"],
         "href": url_for("passports.index") if link else None,
         "note": f"{data['active_passports']} active"},
    ]


# =========================================================================================
# Pages
# =========================================================================================
def _test_or_404(test_id):
    test = get_test(owner_id(), test_id)
    if test is None:
        abort(404)
    return test


def _date_arg(name):
    try:
        return date.fromisoformat(request.args.get(name, "").strip())
    except ValueError:
        return None


@quality_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    mine = owner_id()
    data = stats(mine)
    waiting = [b for b in qc_batches(mine) if b["qc_status"] in (PENDING, IN_PROGRESS)]
    return render_template(
        "quality/index.html", tiles=stat_tiles(data), counts=data,
        waiting=waiting[:8], waiting_total=len(waiting), recent=list_tests(mine)[:8],
    )


@quality_bp.route("/batches")
@role_required(ROLE_MANUFACTURER)
def batches():
    mine = owner_id()
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    status = status if status in QC_STATUSES else ""
    product_id = _as_int(request.args.get("product_id"))
    counts = stats(mine)
    return render_template(
        "quality/batches.html", batches=qc_batches(mine, q, status, product_id),
        q=q, status=status, product_id=product_id, labels=QC_LABELS, counts=counts,
        products=query_all("SELECT id, product_name FROM products WHERE manufacturer_id = %s "
                           "ORDER BY product_name", (mine,)),
    )


@quality_bp.route("/batches/<int:batch_id>/start", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def start(batch_id):
    mine = owner_id()
    existing = test_for_batch(mine, batch_id)
    if existing:
        return redirect(url_for("quality.test", test_id=existing["id"]))
    try:
        test_id = start_test(mine, current_user.id, batch_id)
    except CatalogError as exc:
        if exc.http_status == 404:
            abort(404)
        flash(exc.message, "danger")
        return redirect(url_for("quality.batches"))
    flash("Quality testing has started. Record the measured values, then submit the result.",
          "success")
    return redirect(url_for("quality.test", test_id=test_id))


@quality_bp.route("/tests")
@role_required(ROLE_MANUFACTURER)
def history():
    mine = owner_id()
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    status = status if status in (IN_PROGRESS, PASSED, FAILED) else ""
    date_from, date_to = _date_arg("from"), _date_arg("to")
    product_id = _as_int(request.args.get("product_id"))
    return render_template(
        "quality/history.html",
        tests=list_tests(mine, q, status, date_from, date_to, product_id),
        q=q, status=status, date_from=date_from, date_to=date_to, product_id=product_id,
        labels=QC_LABELS,
        products=query_all("SELECT id, product_name FROM products WHERE manufacturer_id = %s "
                           "ORDER BY product_name", (mine,)),
    )


def _render_test(test, form=None, errors=None, status=200):
    rows = results(test["id"])
    packed = bool(query_one("SELECT id FROM finished_goods_inventory WHERE batch_id = %s "
                            "AND quantity_produced > 0 LIMIT 1", (test["batch_id"],)))
    return render_template(
        "quality/test.html", test=test, rows=rows, counts=summary(rows), packed=packed,
        form=form or {}, errors=errors or {}, today=date.today().isoformat(),
    ), status


@quality_bp.route("/tests/<int:test_id>", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def test(test_id):
    test_row = _test_or_404(test_id)
    if request.method == "GET":
        return _render_test(test_row)

    action = request.form.get("action", "save")
    if action == "refresh":
        try:
            refresh_parameters(owner_id(), current_user.id, test_id)
        except CatalogError as exc:
            flash(exc.message, "danger")
        else:
            flash("The parameter list has been updated to the current parameters and limits.",
                  "success")
        return redirect(url_for("quality.test", test_id=test_id))

    entries = {
        r["parameter_id"]: {
            "value": request.form.get(f"value_{r['parameter_id']}"),
            "observation": request.form.get(f"observation_{r['parameter_id']}"),
        }
        for r in results(test_id)
    }
    header = {k: request.form.get(k) for k in ("tested_by_name", "test_date", "remarks")}
    try:
        decision = {"approve": APPROVE, "reject": REJECT}.get(action)
        status = save_results(owner_id(), current_user.id, test_id, entries, header,
                              submit=action in ("submit", "approve", "reject"),
                              decision=decision)
    except ValidationFailed as exc:
        flash("Please correct the highlighted values and try again.", "danger")
        return _render_test(test_row, request.form.to_dict(), exc.errors, 400)
    except CatalogError as exc:
        flash(exc.message, "danger")
        if exc.field in ("remarks", "decision"):
            return _render_test(test_row, request.form.to_dict(),
                                {exc.field: exc.message}, 400)
        return redirect(url_for("quality.test", test_id=test_id))
    if status == PASSED:
        flash(f"Batch {test_row['batch_code']} is Quality Approved (test {test_row['test_code']}). "
              "You can now pack it in buckets under Packaging.", "success")
    elif status == FAILED:
        flash(f"Batch {test_row['batch_code']} is Quality Rejected (test {test_row['test_code']}). "
              "It cannot be packed, sold, delivered or given a QR Paint Passport.", "warning")
    else:
        flash("The test results have been saved. Submit them when testing is finished.", "success")
    return redirect(url_for("quality.test", test_id=test_id))


# --- Parameters ----------------------------------------------------------------------------
def _product_options(manufacturer_id):
    return query_all("SELECT id, product_name, product_code FROM products "
                     "WHERE manufacturer_id = %s ORDER BY product_name", (manufacturer_id,))


@quality_bp.route("/parameters")
@role_required(ROLE_MANUFACTURER)
def parameters():
    mine = owner_id()
    q = search_text(request.args)
    status = status_filter(request.args)
    raw_product = request.args.get("product_id", "")
    product_id = 0 if raw_product == "all" else _as_int(raw_product)
    return render_template(
        "quality/parameters.html",
        parameters=list_parameters(mine, q, status, product_id),
        q=q, status=status, product_filter=raw_product, products=_product_options(mine),
        value_types=VALUE_TYPES,
    )


def _parameter_form(parameter=None):
    mine = owner_id()
    if parameter is not None:
        form = {**parameter,
                "min_value": fmt_measure(parameter["min_value"]),
                "max_value": fmt_measure(parameter["max_value"]),
                "product_id": parameter["product_id"] or ""}
    else:
        suggestion = next((s for s in SUGGESTED_PARAMETERS
                           if s["parameter_code"] == request.args.get("suggest")), {})
        form = {"value_type": NUMERIC, "is_mandatory": 1, "status": STATUS_ACTIVE,
                "product_id": request.args.get("product_id", ""), **suggestion}
    errors = {}
    if request.method == "POST":
        form = request.form.to_dict()
        form["is_mandatory"] = 1 if request.form.get("is_mandatory") else 0
        v = validate_parameter(request.form, mine)
        errors = v.errors
        if not errors:
            try:
                if parameter is None:
                    create_parameter(mine, v.data)
                else:
                    update_parameter(mine, parameter["id"], v.data)
            except CatalogError as exc:
                errors = {exc.field or "parameter_code": exc.message}
            else:
                flash(f"Quality parameter {v.data['parameter_name']} has been "
                      f"{'saved' if parameter else 'added'}.", "success")
                return redirect(url_for("quality.parameters"))
        flash("Please correct the highlighted fields and try again.", "danger")
    return render_template(
        "quality/parameter_form.html", form=form, errors=errors, parameter=parameter,
        products=_product_options(mine), value_types=VALUE_TYPES,
        suggestions=SUGGESTED_PARAMETERS,
    ), (400 if errors else 200)


@quality_bp.route("/parameters/new", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def new_parameter():
    return _parameter_form()


@quality_bp.route("/parameters/<int:parameter_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit_parameter(parameter_id):
    parameter = get_parameter(owner_id(), parameter_id)
    if parameter is None:
        abort(404)
    return _parameter_form(parameter)


@quality_bp.route("/parameters/<int:parameter_id>/delete", methods=["POST"])
@role_required(ROLE_MANUFACTURER)
def remove_parameter(parameter_id):
    parameter = get_parameter(owner_id(), parameter_id)
    if parameter is None:
        abort(404)
    try:
        delete_parameter(owner_id(), parameter_id)
    except CatalogError as exc:
        flash(exc.message, "warning")
    else:
        flash(f"Quality parameter {parameter['parameter_name']} has been deleted.", "success")
    return redirect(url_for("quality.parameters"))

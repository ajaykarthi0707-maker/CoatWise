"""Phase 5 REST API: quality parameters, quality tests and Digital Product
Passports.

Same conventions as the Phase 3 and 4 APIs: the normal sign-in session, an
``X-CSRFToken`` header on writes, and the response shape
``{"success": true, "data": ...}`` / ``{"success": false, "error": {...}}``.

Access
  Quality parameters and tests: manufacturers read and change only their own;
  Admin reads any manufacturer's (list endpoints need ``?manufacturer_id=``,
  except /quality/stats, which without it covers all manufacturers);
  distributors and dealers get 403. Another manufacturer's record answers 404.
  Passports: every signed-in role may read them (distributors and dealers see
  active passports in lists, and any passport by its ID); only the issuing
  manufacturer creates or revokes one. Signed-out callers get 401.
"""
from datetime import date

from flask import Blueprint, request
from flask_login import current_user

from modules import passports, quality
from modules.catalog_common import CatalogError, jsonable, search_text, status_filter
from modules.manufacturer_api import (
    READ,
    WRITE,
    _invalid,
    _json_body,
    _list_scope,
    _record_scope,
    api_access,
    fail,
    ok,
)
from modules.role_management import ALL_ROLES, ROLE_ADMIN, ROLE_MANUFACTURER

quality_api_bp = Blueprint("quality_api", __name__, url_prefix="/api")


def _body_or_400():
    body = _json_body()
    if body is None:
        raise CatalogError("Request body must be a JSON object.", http_status=400)
    return body


def _int_arg(name):
    value = request.args.get(name, "")
    return int(value) if value.isdigit() and len(value) < 10 else None


def _date_arg(name):
    try:
        return date.fromisoformat(request.args.get(name, "").strip())
    except ValueError:
        return None


def _rows(rows):
    return [jsonable(r) for r in rows]


# --- Quality parameters --------------------------------------------------------------------
def _parameter_or_404(parameter_id):
    scope = _record_scope("quality_parameters", parameter_id)
    parameter = scope and quality.get_parameter(scope, parameter_id)
    if not parameter:
        raise CatalogError("Quality parameter not found.", http_status=404)
    return parameter


def _parameter_json(row):
    data = jsonable(row)
    data["is_mandatory"] = bool(row["is_mandatory"])
    return data


@quality_api_bp.route("/quality/parameters", methods=["GET"])
@api_access(*READ)
def list_parameters():
    scope, error = _list_scope()
    if error:
        return error
    raw = request.args.get("product_id", "")
    product_id = 0 if raw == "all" else _int_arg("product_id")
    rows = quality.list_parameters(scope, search_text(request.args),
                                   status_filter(request.args), product_id)
    return ok([_parameter_json(r) for r in rows])


@quality_api_bp.route("/quality/parameters", methods=["POST"])
@api_access(*WRITE)
def create_parameter():
    v = quality.validate_parameter(_body_or_400(), current_user.id)
    if v.errors:
        return _invalid(v.errors)
    parameter_id = quality.create_parameter(current_user.id, v.data)
    return ok(_parameter_json(quality.get_parameter(current_user.id, parameter_id)), 201)


@quality_api_bp.route("/quality/parameters/<int:parameter_id>", methods=["GET"])
@api_access(*READ)
def get_parameter(parameter_id):
    return ok(_parameter_json(_parameter_or_404(parameter_id)))


@quality_api_bp.route("/quality/parameters/<int:parameter_id>", methods=["PUT"])
@api_access(*WRITE)
def update_parameter(parameter_id):
    """Fields left out of the body keep their current values."""
    current = _parameter_or_404(parameter_id)
    merged = {f: current[f] for f in quality.PARAMETER_FIELDS}
    merged.update(_body_or_400())
    v = quality.validate_parameter(merged, current_user.id)
    if v.errors:
        return _invalid(v.errors)
    quality.update_parameter(current_user.id, parameter_id, v.data)
    return ok(_parameter_json(quality.get_parameter(current_user.id, parameter_id)))


@quality_api_bp.route("/quality/parameters/<int:parameter_id>", methods=["DELETE"])
@api_access(*WRITE)
def delete_parameter(parameter_id):
    _parameter_or_404(parameter_id)
    quality.delete_parameter(current_user.id, parameter_id)
    return ok({"deleted": parameter_id})


# --- Quality tests -------------------------------------------------------------------------
def _test_json(scope, test, full=True):
    data = jsonable(test)
    if full:
        rows = quality.results(test["id"])
        data["results"] = [{**jsonable(r), "is_mandatory": bool(r["is_mandatory"])} for r in rows]
        data["summary"] = quality.summary(rows)
    return data


def _test_or_404(test_id):
    scope = _record_scope("quality_tests", test_id)
    test = scope and quality.get_test(scope, test_id)
    if not test:
        raise CatalogError("Quality test not found.", http_status=404)
    return scope, test


def _result_entries(body):
    items = body.get("results", [])
    if not isinstance(items, list):
        raise CatalogError("results must be a list of {parameter_id, value, observation}.",
                           field="results", http_status=400)
    entries = {}
    for item in items:
        parameter_id = item.get("parameter_id") if isinstance(item, dict) else None
        if isinstance(parameter_id, bool) or not isinstance(parameter_id, int):
            raise CatalogError("Each result needs a numeric parameter_id.", field="results",
                               http_status=400)
        entries[parameter_id] = {"value": item.get("value"),
                                 "observation": item.get("observation")}
    header = {k: body[k] for k in ("tested_by_name", "test_date", "remarks") if k in body}
    return entries, header, body.get("decision")


def _save(test_id, submit):
    _, test = _test_or_404(test_id)
    if current_user.role != ROLE_MANUFACTURER:
        raise CatalogError("Quality test not found.", http_status=404)
    body = _json_body() if (submit and not request.get_data()) else _body_or_400()
    entries, header, decision = _result_entries(body or {})
    try:
        quality.save_results(current_user.id, current_user.id, test_id, entries, header, submit,
                             decision if submit else None)
    except quality.ValidationFailed as exc:
        return _invalid(exc.errors)
    return ok(_test_json(current_user.id, quality.get_test(current_user.id, test["id"])))


@quality_api_bp.route("/quality/batches", methods=["GET"])
@api_access(*READ)
def list_quality_batches():
    scope, error = _list_scope()
    if error:
        return error
    rows = quality.qc_batches(scope, search_text(request.args),
                              request.args.get("status", "").upper(), _int_arg("product_id"))
    return ok(_rows(rows))


@quality_api_bp.route("/quality/batches/<int:batch_id>/tests", methods=["POST"])
@api_access(*WRITE)
def start_test(batch_id):
    body = _json_body() or {}
    test_id = quality.start_test(current_user.id, current_user.id, batch_id,
                                 body.get("tested_by_name"), body.get("test_date"))
    return ok(_test_json(current_user.id, quality.get_test(current_user.id, test_id)), 201)


@quality_api_bp.route("/quality/tests", methods=["GET"])
@api_access(*READ)
def list_tests():
    scope, error = _list_scope()
    if error:
        return error
    rows = quality.list_tests(scope, search_text(request.args),
                              request.args.get("status", "").upper(), _date_arg("from"),
                              _date_arg("to"), _int_arg("product_id"))
    return ok([_test_json(scope, r, full=False) for r in rows])


@quality_api_bp.route("/quality/tests/<int:test_id>", methods=["GET"])
@api_access(*READ)
def get_test(test_id):
    scope, test = _test_or_404(test_id)
    return ok(_test_json(scope, test))


@quality_api_bp.route("/quality/tests/<int:test_id>/results", methods=["PUT"])
@api_access(*WRITE)
def save_results(test_id):
    return _save(test_id, submit=False)


@quality_api_bp.route("/quality/tests/<int:test_id>/submit", methods=["POST"])
@api_access(*WRITE)
def submit_test(test_id):
    return _save(test_id, submit=True)


@quality_api_bp.route("/quality/tests/<int:test_id>/refresh", methods=["POST"])
@api_access(*WRITE)
def refresh_test(test_id):
    _test_or_404(test_id)
    quality.refresh_parameters(current_user.id, current_user.id, test_id)
    return ok(_test_json(current_user.id, quality.get_test(current_user.id, test_id)))


@quality_api_bp.route("/quality/stats", methods=["GET"])
@api_access(*READ)
def stats():
    if current_user.role == ROLE_ADMIN and not request.args.get("manufacturer_id"):
        data = quality.stats()
    else:
        scope, error = _list_scope()
        if error:
            return error
        data = quality.stats(scope)
    return ok(jsonable(data))


# --- Digital Product Passports ---------------------------------------------------------------
def _passport_json(passport, full=True):
    data = jsonable(passport)
    owner = (current_user.role == ROLE_MANUFACTURER
             and passport["manufacturer_id"] == current_user.id)
    if owner or current_user.role == ROLE_ADMIN:
        data["verify_url"] = passports.verify_url(passport["verify_token"])
    else:  # the token is the secret part of the QR link; it is printed on the product
        data.pop("verify_token", None)
    if full:
        data["quality_results"] = [{**jsonable(r), "is_mandatory": bool(r["is_mandatory"])}
                                   for r in passports.passport_results(passport)]
    return data


@quality_api_bp.route("/passports", methods=["GET"])
@api_access(*ALL_ROLES)
def list_passports():
    q = search_text(request.args)
    status = request.args.get("status", "").upper()
    if current_user.role == ROLE_MANUFACTURER:
        rows = passports.list_passports(current_user.id, q, status)
    elif current_user.role == ROLE_ADMIN:
        scope = None
        if request.args.get("manufacturer_id"):
            scope, error = _list_scope()
            if error:
                return error
        rows = passports.list_passports(scope, q, status)
    else:
        rows = passports.list_passports(q=q, active_only=True)
    return ok([_passport_json(r, full=False) for r in rows])


@quality_api_bp.route("/passports", methods=["POST"])
@api_access(*WRITE)
def issue_passport():
    body = _body_or_400()
    batch_id = body.get("batch_id")
    if isinstance(batch_id, bool) or not isinstance(batch_id, int):
        return _invalid({"batch_id": "batch_id must be the numeric ID of a production batch."})
    code = passports.issue_passport(current_user.id, current_user.id, batch_id,
                                    body.get("expiry_date"))
    return ok(_passport_json(passports.get_by_code(code)), 201)


@quality_api_bp.route("/passports/lookup", methods=["GET"])
@api_access(*ALL_ROLES)
def lookup_passport():
    """Find a passport by passport ID or by a scanned verification link (?code=)."""
    passport = passports.find(request.args.get("code", "")[:300])
    if passport is None:
        return fail("No product passport matches this code. The product may not be genuine.", 404)
    return ok(_passport_json(passport))


@quality_api_bp.route("/passports/<code>", methods=["GET"])
@api_access(*ALL_ROLES)
def get_passport(code):
    passport = passports.get_by_code(code.upper())
    if passport is None:
        return fail("Passport not found.", 404)
    return ok(_passport_json(passport))


@quality_api_bp.route("/passports/<code>/revoke", methods=["POST"])
@api_access(*WRITE)
def revoke_passport(code):
    body = _body_or_400()
    passports.revoke_passport(current_user.id, current_user.id, code.upper(), body.get("reason"))
    return ok(_passport_json(passports.get_by_code(code.upper())))

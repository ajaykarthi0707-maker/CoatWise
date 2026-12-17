"""Phase 7 - Reports & Analytics pages, exports and API.

    GET /reports                       the signed-in user's analytics dashboard
    GET /reports/export.pdf|.xlsx      the same report as a PDF / Excel file
    GET /api/reports                   the same report as JSON

All take ?period=today|7d|30d|this_month|prev_month|this_year|all|custom
(&from=YYYY-MM-DD&to=YYYY-MM-DD). Every role sees only its own records; the
Admin sees all of them. Nothing here changes any record.
"""
from flask import Blueprint, Response, abort, flash, render_template, request
from flask_login import current_user

from modules import report_export
from modules.manufacturer_api import api_access, fail, ok
from modules.reports import (
    EXPORT_LIMIT,
    GRAINS,
    PERIODS,
    build_report,
    parse_period,
)
from modules.role_management import (
    ROLE_ADMIN,
    ROLE_DEALER,
    ROLE_DISTRIBUTOR,
    ROLE_MANUFACTURER,
    role_required,
)

reports_bp = Blueprint("reports", __name__)
ALL_ROLES = (ROLE_MANUFACTURER, ROLE_DISTRIBUTOR, ROLE_DEALER, ROLE_ADMIN)
EXPORTS = {
    "pdf": ("application/pdf", report_export.to_pdf),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             report_export.to_xlsx),
}


@reports_bp.app_template_filter("report_cell")
def report_cell(value, kind="text"):
    return report_export.cell_text(value, kind)


@reports_bp.app_template_filter("report_sort")
def report_sort(value):
    return report_export.sort_value(value)


@reports_bp.route("/reports")
@role_required(*ALL_ROLES)
def index():
    period = parse_period(request.args)
    if period.error:
        flash(period.error, "warning")
    report = build_report(current_user, period)
    return render_template("reports/index.html", report=report, period=period,
                           periods=PERIODS, grains=GRAINS)


@reports_bp.route("/reports/export.<fmt>")
@role_required(*ALL_ROLES)
def export(fmt):
    if fmt not in EXPORTS:
        abort(404)
    period = parse_period(request.args)
    report = build_report(current_user, period, limit=EXPORT_LIMIT)
    # ?section=<id> exports one report (e.g. Production, Sales, Inventory) on its own.
    section_id = request.args.get("section", "").strip()
    if section_id:
        chosen = [s for s in report["sections"] if s["id"] == section_id]
        if not chosen:
            abort(404)
        report = dict(report, sections=chosen,
                      title=f"{report['title']} - {chosen[0]['title']}")
    mimetype, writer = EXPORTS[fmt]
    name = report_export.filename(report, current_user, fmt)
    if section_id:
        name = name.replace("-report-", f"-{section_id}-report-", 1)
    return Response(writer(report, current_user), mimetype=mimetype, headers={
        "Content-Disposition": f'attachment; filename="{name}"'})


def _json(report):
    def rows(t):
        return [{k: report_export.json_value(v) for k, v in r.items()} for r in t["rows"]]

    return {
        "title": report["title"], "subtitle": report["subtitle"],
        "period": report["period"].as_dict(),
        "generated_at": report["generated_at"].isoformat(timespec="seconds"),
        "sections": [{
            "id": s["id"], "title": s["title"], "notes": s["notes"],
            "kpis": [{k: report_export.json_value(v) for k, v in kpi.items()
                      if k in ("label", "value", "raw", "note")} for kpi in s["kpis"]],
            "charts": [{k: c[k] for k in ("id", "title", "type", "labels", "datasets", "grains",
                                          "grain", "money", "has_data")} for c in s["charts"]],
            "tables": [{"id": t["id"], "title": t["title"], "columns": t["columns"],
                        "rows": rows(t), "truncated": t["truncated"],
                        "totals": {k: report_export.json_value(v)
                                   for k, v in (t["totals"] or {}).items()}}
                       for t in s["tables"]],
        } for s in report["sections"]],
    }


@reports_bp.route("/api/reports")
@api_access(*ALL_ROLES)
def api_report():
    period = parse_period(request.args)
    if period.error:
        return fail(period.error, 400, {"period": period.error})
    return ok(_json(build_report(current_user, period)))

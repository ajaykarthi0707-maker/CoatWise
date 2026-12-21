"""Manufacturer -> Operating Expenses: labour, electricity and water charges,
used by Manufacturer -> Profit & Loss (and nowhere else).

Amounts
* Defaults, monthly: labour 20,000, electricity 10,000, water 5,000 (35,000).
  The manufacturer can change a default from a month on (this month or
  later); earlier months keep the default they had (``operating_expenses``).
* Entries (``operating_expense_entries``): a weekly or a monthly amount for one
  charge. Editing an entry keeps the old one as REPLACED, for the history.

The simple rule: a week is a quarter of a month.
    weekly amount  = monthly amount / 4
    monthly amount = weekly amount x 4
Each month is split into 4 weeks: days 1-7, 8-14, 15-21 and 22 to the end.
For one charge and one month:
    a monthly entry          -> that amount (each week = amount / 4);
    weekly entries           -> each entry is the amount of the week it starts
                                in; a week without one = default / 4;
    nothing entered          -> the default monthly amount.
A month has either a monthly entry or weekly entries, never both, so a
period is never counted twice.

Charging a report period: a month it covers fully (or up to today, for the
month in progress) is charged its whole month; otherwise each of its weeks is
charged in proportion to the days covered. Expenses start in the month the
manufacturer began using CoatWise.
"""
import calendar
from collections import OrderedDict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from database.db import execute, query_all, query_one, transaction
from modules.catalog_common import fmt_money
from modules.role_management import ROLE_MANUFACTURER, role_required

operating_expenses_bp = Blueprint("operating_expenses", __name__,
                                  url_prefix="/manufacturer/operating-expenses")

# key -> (database code, label, default column)
CHARGES = OrderedDict([
    ("labour", ("LABOUR", "Labour charges", "labour_charges")),
    ("electricity", ("ELECTRICITY", "Electricity charges", "electricity_charges")),
    ("water", ("WATER", "Water charges", "water_charges")),
])
LABELS = OrderedDict((k, v[1]) for k, v in CHARGES.items())
COLUMNS = {k: v[2] for k, v in CHARGES.items()}
KEY_OF = {v[0]: k for k, v in CHARGES.items()}
DEFAULTS = OrderedDict([
    ("labour", Decimal("20000.00")),
    ("electricity", Decimal("10000.00")),
    ("water", Decimal("5000.00")),
])
WEEKS = 4
MAX_AMOUNT = Decimal("9999999999.99")
CENT = Decimal("0.01")
ZERO = Decimal("0")


def money(value):
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


def month_start(day):
    return day.replace(day=1)


def month_end(day):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def next_month(day):
    return month_end(day) + timedelta(days=1)


def month_weeks(first):
    """The 4 weeks of a month: (number, first day, last day); week 4 runs to the end."""
    last = month_end(first)
    return [(n, first + timedelta(days=7 * (n - 1)),
             last if n == WEEKS else first + timedelta(days=7 * n - 1)) for n in range(1, WEEKS + 1)]


def week_number(day):
    return min((day.day - 1) // 7 + 1, WEEKS)


# --- Defaults -------------------------------------------------------------------------------
def default_history(manufacturer_id):
    """Every change of the defaults, newest month first."""
    rows = query_all(
        "SELECT e.*, u.full_name AS updated_by_name FROM operating_expenses e "
        "LEFT JOIN users u ON u.id = e.updated_by WHERE e.manufacturer_id = %s "
        "ORDER BY e.effective_month DESC", (manufacturer_id,))
    for row in rows:
        row["amounts"] = OrderedDict((k, Decimal(row[COLUMNS[k]])) for k in CHARGES)
    return rows


def defaults_for(manufacturer_id, month, saved=None):
    """Default monthly amounts of ``month``: the latest change made from that
    month or earlier, else the built-in defaults. Returns (amounts, row or None)."""
    first = month_start(month)
    for row in (saved if saved is not None else default_history(manufacturer_id)):
        if row["effective_month"] <= first:
            return OrderedDict(row["amounts"]), row
    return OrderedDict(DEFAULTS), None


def save_default(manufacturer_id, user_id, key, monthly, effective_month, note=None):
    """Change one charge's default monthly amount from ``effective_month`` on."""
    amounts, _ = defaults_for(manufacturer_id, effective_month)
    amounts[key] = monthly
    execute(
        "INSERT INTO operating_expenses (manufacturer_id, effective_month, labour_charges, "
        "electricity_charges, water_charges, note, updated_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
        "labour_charges = VALUES(labour_charges), "
        "electricity_charges = VALUES(electricity_charges), "
        "water_charges = VALUES(water_charges), note = VALUES(note), "
        "updated_by = VALUES(updated_by)",
        (manufacturer_id, month_start(effective_month), amounts["labour"],
         amounts["electricity"], amounts["water"], note, user_id))


# --- Entries --------------------------------------------------------------------------------
ENTRY_SELECT = (
    "SELECT e.*, u.full_name AS recorded_by_name FROM operating_expense_entries e "
    "LEFT JOIN users u ON u.id = e.recorded_by WHERE e.manufacturer_id = %s")


def _decorate(row):
    row["key"] = KEY_OF[row["category"]]
    row["label"] = LABELS[row["key"]]
    amount = Decimal(row["amount"])
    if row["period_type"] == "MONTHLY":
        row["period_text"] = row["period_start"].strftime("%B %Y")
        row["monthly"], row["weekly"] = amount, money(amount / WEEKS)
    else:
        row["period_text"] = (f"{row['period_start']:%d %b} - {row['period_end']:%d %b %Y} "
                              f"(week {week_number(row['period_start'])} of "
                              f"{row['period_start']:%B})")
        row["weekly"], row["monthly"] = amount, amount * WEEKS
    return row


def entries(manufacturer_id, key=None, include_replaced=False):
    sql, params = ENTRY_SELECT, [manufacturer_id]
    if key:
        sql += " AND e.category = %s"
        params.append(CHARGES[key][0])
    if not include_replaced:
        sql += " AND e.status = 'ACTIVE'"
    sql += " ORDER BY e.period_start DESC, e.period_type, e.id DESC"
    return [_decorate(r) for r in query_all(sql, params)]


def entry(manufacturer_id, entry_id):
    row = query_one(ENTRY_SELECT + " AND e.id = %s", (manufacturer_id, entry_id))
    return _decorate(row) if row else None


def _amount(source, name, errors, label="amount"):
    text = str(source.get(name, "")).strip().replace(",", "")
    try:
        value = Decimal(text)
        if not value.is_finite() or value < 0 or value > MAX_AMOUNT \
                or value != value.quantize(CENT):
            raise ValueError
        return value
    except (ArithmeticError, ValueError):
        errors[name] = f"Enter the {label} in rupees (0 or more, up to 2 decimals)."
        return None


def _date(source, name, errors, label):
    try:
        return date.fromisoformat(str(source.get(name, "")).strip())
    except ValueError:
        errors[name] = f"Choose the {label}."
        return None


def validate_entry(manufacturer_id, key, period_type, source, exclude_id=None):
    """(data, errors) for a weekly or a monthly entry of one charge."""
    errors, data = {}, {"key": key, "period_type": period_type}
    data["amount"] = _amount(source, "amount", errors)
    description = str(source.get("description", "")).strip()
    if len(description) > 255:
        errors["description"] = "Keep the description under 255 characters."
    data["description"] = description or None
    if period_type == "WEEKLY":
        start = _date(source, "week_start", errors, "week start date")
        end = _date(source, "week_end", errors, "week end date")
        if start and end:
            if end < start:
                errors["week_end"] = "The week must end on or after its start date."
            elif (end - start).days > 6:
                errors["week_end"] = "A week is at most 7 days."
        data["start"], data["end"] = start, end
    else:
        try:
            month, year = int(source.get("month", "")), int(source.get("year", ""))
            data["start"] = date(year, month, 1)
            data["end"] = month_end(data["start"])
            if not 2000 <= year <= 2100:
                raise ValueError
        except (TypeError, ValueError):
            errors["month"] = "Choose the month and enter the year."
            data["start"] = data["end"] = None
    if not errors:
        problem = _clash(manufacturer_id, key, period_type, data["start"], exclude_id)
        if problem:
            errors["week_start" if period_type == "WEEKLY" else "month"] = problem
    return data, errors


def _clash(manufacturer_id, key, period_type, start, exclude_id=None):
    """Why the entry would count a period twice, or None."""
    first, label = month_start(start), LABELS[key].lower()
    rows = query_all(
        "SELECT id, period_type, period_start FROM operating_expense_entries "
        "WHERE manufacturer_id = %s AND category = %s AND status = 'ACTIVE' "
        "AND period_start BETWEEN %s AND %s AND id <> %s",
        (manufacturer_id, CHARGES[key][0], first, month_end(first), exclude_id or 0))
    if any(r["period_type"] == "MONTHLY" for r in rows):
        return (f"A monthly {label} entry already covers {first:%B %Y}. Edit it instead, "
                "so the month is not counted twice.")
    weekly = [r for r in rows if r["period_type"] == "WEEKLY"]
    if period_type == "MONTHLY" and weekly:
        return (f"Weekly {label} entries already cover {first:%B %Y}. Edit those instead, "
                "so the month is not counted twice.")
    n = week_number(start)
    if any(week_number(r["period_start"]) == n for r in weekly):
        w = month_weeks(first)[n - 1]
        return (f"A weekly {label} entry already covers week {n} of {first:%B} "
                f"({w[1]:%d} - {w[2]:%d %b}). Edit it instead.")
    return None


def add_entry(manufacturer_id, user_id, data):
    _, new_id = execute(
        "INSERT INTO operating_expense_entries (manufacturer_id, category, period_type, "
        "period_start, period_end, amount, description, recorded_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (manufacturer_id, CHARGES[data["key"]][0], data["period_type"], data["start"],
         data["end"], data["amount"], data["description"], user_id))
    return new_id


def edit_entry(manufacturer_id, user_id, old_id, data):
    """Save the new values as a new entry; the old one stays, marked REPLACED."""
    with transaction():
        new_id = add_entry(manufacturer_id, user_id, data)
        execute("UPDATE operating_expense_entries SET status = 'REPLACED', replaced_by = %s "
                "WHERE id = %s AND manufacturer_id = %s", (new_id, old_id, manufacturer_id))
    return new_id


# --- Charging a report period ------------------------------------------------------------
def business_start(manufacturer_id):
    """First day of the month the manufacturer began: account, first batch or
    first delivery, whichever is earliest."""
    row = query_one(
        "SELECT LEAST(u.created_at, "
        "  COALESCE((SELECT MIN(b.created_at) FROM production_batches b "
        "            WHERE b.manufacturer_id = u.id), u.created_at), "
        "  COALESCE((SELECT MIN(o.delivered_at) FROM orders o WHERE o.supplier_id = u.id "
        "            AND o.delivered_at IS NOT NULL), u.created_at)) AS began "
        "FROM users u WHERE u.id = %s", (manufacturer_id,))
    began = row["began"] if row and row["began"] else None
    return month_start(began.date() if hasattr(began, "date") else began) if began else None


def month_plan(manufacturer_id, first, saved=None):
    """For each charge, the amount of each of the month's 4 weeks and of the
    whole month, and where they come from."""
    defaults, _ = defaults_for(manufacturer_id, first, saved)
    rows = query_all(
        "SELECT category, period_type, period_start, amount FROM operating_expense_entries "
        "WHERE manufacturer_id = %s AND status = 'ACTIVE' AND period_start BETWEEN %s AND %s",
        (manufacturer_id, first, month_end(first)))
    plan = OrderedDict()
    for key in CHARGES:
        mine = [r for r in rows if KEY_OF[r["category"]] == key]
        monthly = next((Decimal(r["amount"]) for r in mine if r["period_type"] == "MONTHLY"), None)
        weekly = {week_number(r["period_start"]): Decimal(r["amount"])
                  for r in mine if r["period_type"] == "WEEKLY"}
        if monthly is not None:
            month, source = monthly, "Monthly entry"
            weeks = [monthly / WEEKS] * WEEKS
        elif weekly:
            weeks = [weekly.get(n, defaults[key] / WEEKS) for n in range(1, WEEKS + 1)]
            month = sum(weeks, ZERO)
            source = "Weekly entries" if len(weekly) == WEEKS else "Weekly entries + default"
        else:
            month, source = defaults[key], "Default"
            weeks = [defaults[key] / WEEKS] * WEEKS
        plan[key] = {"month": month, "weeks": weeks, "source": source}
    return plan


def charges(manufacturer_id, start, end, today=None):
    """Operating expenses of the days ``start``..``end`` (both included), month
    by month. Returns {"months": [...], "amounts": {...}, "total": ...}."""
    today = today or date.today()
    began = business_start(manufacturer_id)
    saved = default_history(manufacturer_id)
    months, totals = [], OrderedDict((k, ZERO) for k in CHARGES)
    if began is not None:
        start = max(start, began)
        end = min(end, month_end(today))  # nothing for months not yet begun
    if began is None or start > end:
        return {"months": months, "amounts": totals, "total": ZERO}
    first = month_start(start)
    while first <= end:
        last = month_end(first)
        frm, to = max(start, first), min(end, last)
        whole = frm == first and (to == last or (to >= today and today <= last))
        plan = month_plan(manufacturer_id, first, saved)
        amounts = OrderedDict()
        for key, p in plan.items():
            if whole:
                amounts[key] = money(p["month"])
            else:
                part = ZERO
                for (n, w_from, w_to), value in zip(month_weeks(first), p["weeks"]):
                    days = (min(to, w_to) - max(frm, w_from)).days + 1
                    if days > 0:
                        part += value * days / ((w_to - w_from).days + 1)
                amounts[key] = money(part)
            totals[key] += amounts[key]
        sources = {p["source"] for p in plan.values()}
        months.append({
            "month": first, "label": first.strftime("%b %Y"), "from": frm, "to": to,
            "days": (to - frm).days + 1, "days_in_month": last.day, "whole": whole,
            "amounts": amounts, "total": sum(amounts.values(), ZERO),
            "sources": OrderedDict((k, p["source"]) for k, p in plan.items()),
            "source": "Default" if sources == {"Default"} else "Entered",
        })
        first = next_month(first)
    return {"months": months, "amounts": totals, "total": sum(totals.values(), ZERO)}


# --- Pages ----------------------------------------------------------------------------------
def _form_defaults(today):
    return {"week_start": (today - timedelta(days=today.weekday())).isoformat(),
            "week_end": (today - timedelta(days=today.weekday()) + timedelta(days=6)).isoformat(),
            "month": str(today.month), "year": str(today.year),
            "effective_month": today.strftime("%Y-%m"), "per": "MONTH"}


def _charge_page(key):
    today = date.today()
    mine = current_user.id
    form, errors, which = _form_defaults(today), {}, None
    if request.method == "POST":
        which = request.form.get("form")
        form = dict(form, **request.form.to_dict())
        if which in ("weekly", "monthly"):
            data, errors = validate_entry(mine, key, which.upper(), request.form)
            if not errors:
                add_entry(mine, mine, data)
                flash(f"{LABELS[key]} of {fmt_money(data['amount'])} added for "
                      + (f"{data['start']:%d %b} - {data['end']:%d %b %Y}" if which == "weekly"
                         else f"{data['start']:%B %Y}") + ".", "success")
                return redirect(url_for(f"operating_expenses.{key}"))
        elif which == "default":
            amount = _amount(request.form, "default_amount", errors, "default amount")
            per = request.form.get("per", "MONTH")
            try:
                year, month = (int(x) for x in request.form.get("effective_month", "").split("-"))
                effective = date(year, month, 1)
                if effective < month_start(today):
                    errors["effective_month"] = ("Choose this month or a later one: earlier "
                                                 "months keep their default.")
            except (TypeError, ValueError):
                errors["effective_month"] = "Choose the month the default applies from."
            if not errors:
                monthly = amount * WEEKS if per == "WEEK" else amount
                save_default(mine, mine, key, monthly, effective)
                flash(f"Default {LABELS[key].lower()} saved: {fmt_money(monthly)} a month "
                      f"({fmt_money(monthly / WEEKS)} a week) from {effective:%B %Y}.", "success")
                return redirect(url_for(f"operating_expenses.{key}"))
        else:
            abort(400)
        flash("Please correct the highlighted fields and try again.", "danger")
    default, row = defaults_for(mine, today)
    plan = month_plan(mine, month_start(today))[key]
    return render_template(
        "operating_expenses/charge.html", key=key, label=LABELS[key], form=form,
        errors=errors, which=which, rows=entries(mine, key),
        default=default[key], default_row=row, built_in=DEFAULTS[key], plan=plan,
        this_month=today, weeks=month_weeks(month_start(today)),
        months=[(n, calendar.month_name[n]) for n in range(1, 13)],
    ), (400 if errors else 200)


@operating_expenses_bp.route("")
@role_required(ROLE_MANUFACTURER)
def index():
    return redirect(url_for("operating_expenses.labour"))


@operating_expenses_bp.route("/labour", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def labour():
    return _charge_page("labour")


@operating_expenses_bp.route("/electricity", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def electricity():
    return _charge_page("electricity")


@operating_expenses_bp.route("/water", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def water():
    return _charge_page("water")


@operating_expenses_bp.route("/<key>/entries/<int:entry_id>/edit", methods=["GET", "POST"])
@role_required(ROLE_MANUFACTURER)
def edit(key, entry_id):
    mine = current_user.id
    row = entry(mine, entry_id)
    if key not in CHARGES or row is None or row["key"] != key:
        abort(404)
    if row["status"] != "ACTIVE":
        flash("This entry was replaced by a later edit; edit the current one.", "warning")
        return redirect(url_for(f"operating_expenses.{key}"))
    form = {"amount": f"{row['amount']:.2f}", "description": row["description"] or "",
            "week_start": row["period_start"].isoformat(), "week_end": row["period_end"].isoformat(),
            "month": str(row["period_start"].month), "year": str(row["period_start"].year)}
    errors = {}
    if request.method == "POST":
        form = dict(form, **request.form.to_dict())
        data, errors = validate_entry(mine, key, row["period_type"], request.form,
                                      exclude_id=entry_id)
        if not errors:
            edit_entry(mine, mine, entry_id, data)
            flash(f"{LABELS[key]} updated to {fmt_money(data['amount'])}. The earlier amount "
                  "is kept in Expense History.", "success")
            return redirect(url_for(f"operating_expenses.{key}"))
        flash("Please correct the highlighted fields and try again.", "danger")
    return render_template("operating_expenses/edit.html", key=key, label=LABELS[key], row=row,
                           form=form, errors=errors,
                           months=[(n, calendar.month_name[n]) for n in range(1, 13)]), \
        (400 if errors else 200)


@operating_expenses_bp.route("/history")
@role_required(ROLE_MANUFACTURER)
def history():
    mine = current_user.id
    key = request.args.get("charge", "")
    key = key if key in CHARGES else ""
    return render_template("operating_expenses/history.html", rows=entries(mine, key or None, True),
                           defaults=default_history(mine), charge=key, labels=LABELS,
                           built_in=DEFAULTS)

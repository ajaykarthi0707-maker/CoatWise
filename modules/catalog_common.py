"""Shared pieces of the Phase 3 manufacturer modules (products, raw materials,
formulations): units of measurement, input validation and small helpers.

Units belong to a *dimension* (mass, volume or count). Quantities can only be
converted, compared or added within one dimension - kilograms are never added
to litres.
"""
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import abort
from flask_login import current_user

from database.db import query_one
from modules.role_management import ROLE_MANUFACTURER

# --- Status --------------------------------------------------------------------
STATUS_ACTIVE = "ACTIVE"
STATUS_INACTIVE = "INACTIVE"
RECORD_STATUSES = (STATUS_ACTIVE, STATUS_INACTIVE)

# --- Units ----------------------------------------------------------------------
MASS, VOLUME, COUNT = "mass", "volume", "count"

# unit -> (dimension, factor to the dimension's base unit, label)
UNITS = {
    "kg": (MASS, Decimal("1"), "Kilograms (kg)"),
    "g": (MASS, Decimal("0.001"), "Grams (g)"),
    "L": (VOLUME, Decimal("1"), "Litres (L)"),
    "ml": (VOLUME, Decimal("0.001"), "Millilitres (ml)"),
    "pcs": (COUNT, Decimal("1"), "Pieces (pcs)"),
}
BASE_UNIT = {MASS: "kg", VOLUME: "L", COUNT: "pcs"}
UNIT_CHOICES = [(code, label) for code, (_, _, label) in UNITS.items()]
_UNIT_LOOKUP = {code.lower(): code for code in UNITS}

QUANTITY_PLACES = Decimal("0.001")
PRICE_PLACES = Decimal("0.01")
MAX_QUANTITY = Decimal("99999999999.999")  # DECIMAL(14, 3)
MAX_PRICE = Decimal("9999999999.99")  # DECIMAL(12, 2)

CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9\-_/.]{0,39}$")
SEARCH_MAX_LENGTH = 100


def normalize_unit(value):
    """'KG', 'l', ' ml ' -> 'kg', 'L', 'ml'. None when not a known unit."""
    return _UNIT_LOOKUP.get(str(value or "").strip().lower())


def dimension(unit):
    return UNITS[unit][0]


def compatible(unit_a, unit_b):
    return dimension(unit_a) == dimension(unit_b)


def convert(quantity, from_unit, to_unit):
    """Convert between two units of the same dimension."""
    if not compatible(from_unit, to_unit):
        raise ValueError(f"Cannot convert {from_unit} to {to_unit}.")
    return Decimal(quantity) * UNITS[from_unit][1] / UNITS[to_unit][1]


def round_quantity(value):
    return Decimal(value).quantize(QUANTITY_PLACES, rounding=ROUND_HALF_UP)


def fmt_quantity(value):
    """Decimal('40.000') -> '40', Decimal('2.500') -> '2.5'."""
    if value is None:
        return ""
    text = f"{round_quantity(value):f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def totals_by_dimension(lines):
    """Sum (quantity, unit) pairs separately for each dimension.

    Returns [(base_unit, total)] such as [('kg', 35), ('L', 60)], never a
    single figure that would mix incompatible units.
    """
    totals = {}
    for quantity, unit in lines:
        dim = dimension(unit)
        totals[dim] = totals.get(dim, Decimal("0")) + convert(quantity, unit, BASE_UNIT[dim])
    return [
        (BASE_UNIT[dim], round_quantity(totals[dim]))
        for dim in (MASS, VOLUME, COUNT)
        if dim in totals
    ]


# --- Validation ------------------------------------------------------------------
class Validator:
    """Collects cleaned values and per-field error messages for one submission."""

    def __init__(self, source):
        self.source = source if source is not None else {}
        self.data = {}
        self.errors = {}

    def raw(self, field):
        value = self.source.get(field)
        return "" if value is None else str(value).strip()

    def error(self, field, message):
        self.errors.setdefault(field, message)

    def text(self, field, label, max_length, required=True):
        value = self.raw(field)
        if not value:
            if required:
                self.error(field, f"{label} is required.")
            value = None
        elif len(value) > max_length:
            self.error(field, f"{label} must be at most {max_length} characters.")
        self.data[field] = value
        return value

    def code(self, field, label):
        value = self.raw(field).upper()
        if not value:
            self.error(field, f"{label} is required.")
        elif not CODE_PATTERN.match(value):
            self.error(
                field,
                f"{label} may use only letters, digits, '-', '_', '/' and '.' "
                "(at most 40 characters).",
            )
        self.data[field] = value
        return value

    def unit(self, field, label="Unit of measurement"):
        value = normalize_unit(self.raw(field))
        if value is None:
            self.error(field, f"{label} must be one of: kg, g, L, ml, pcs.")
        self.data[field] = value
        return value

    def status(self, field="status", default=STATUS_ACTIVE):
        value = self.raw(field).upper() or default
        if value not in RECORD_STATUSES:
            self.error(field, "Status must be Active or Inactive.")
        self.data[field] = value
        return value

    def number(self, field, label, *, places, maximum, required=True,
               default=None, positive=False):
        value, problem = parse_number(
            self.source.get(field), label, places=places, maximum=maximum,
            required=required, positive=positive,
        )
        if problem:
            self.error(field, problem)
        elif value is None:
            value = default
        self.data[field] = value
        return value

    def quantity(self, field, label, **kwargs):
        return self.number(field, label, places=QUANTITY_PLACES, maximum=MAX_QUANTITY, **kwargs)

    def price(self, field, label, **kwargs):
        return self.number(field, label, places=PRICE_PLACES, maximum=MAX_PRICE, **kwargs)


def parse_number(value, label, *, places, maximum, required=True, positive=False):
    """Parse a decimal amount. Returns (Decimal or None, error message or None).

    Negative values are always rejected; ``positive`` also rejects zero.
    """
    if isinstance(value, bool):  # JSON true/false are not numbers here
        return None, f"{label} must be a number."
    text = "" if value is None else str(value).strip()
    if not text:
        return None, (f"{label} is required." if required else None)
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None, f"{label} must be a number."
    if not number.is_finite():
        return None, f"{label} must be a number."
    if number < 0:
        return None, f"{label} cannot be negative."
    if positive and number == 0:
        return None, f"{label} must be greater than zero."
    if number != number.quantize(places, rounding=ROUND_HALF_UP):
        decimals = -places.as_tuple().exponent
        return None, f"{label} may have at most {decimals} decimal places."
    if number > maximum:
        return None, f"{label} is too large."
    return number.quantize(places), None


def like_pattern(text):
    """``text`` as a LIKE pattern, with its own wildcards taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_text(source):
    return (source.get("q") or "").strip()[:SEARCH_MAX_LENGTH]


def status_filter(source):
    value = (source.get("status") or "").strip().upper()
    return value if value in RECORD_STATUSES else ""


def is_duplicate_key(error):
    """True for MySQL error 1062 (duplicate entry on a unique key)."""
    return bool(error.args) and error.args[0] == 1062


def manufacturer_name(manufacturer_id):
    """The company of a manufacturer account, or 404 (Admin read-only pages)."""
    row = query_one(
        "SELECT id, company_name, full_name FROM users WHERE id = %s AND role = %s",
        (manufacturer_id, ROLE_MANUFACTURER),
    )
    if row is None:
        abort(404)
    return row


def owner_id():
    """The manufacturer whose records the signed-in user manages."""
    return current_user.id


class CatalogError(Exception):
    """A rule that stops a save or delete (duplicate code, record in use...).

    ``http_status`` is what the REST API answers; pages show ``message``.
    """

    def __init__(self, message, field=None, http_status=409):
        super().__init__(message)
        self.message = message
        self.field = field
        self.http_status = http_status


def jsonable(row):
    """A database row as JSON-friendly values (Decimal -> number, dates -> ISO)."""
    out = {}
    for key, value in row.items():
        if isinstance(value, Decimal):
            out[key] = float(value)
        elif hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


def fmt_money(value):
    """Decimal('1234.5') -> '₹1,234.50'."""
    if value is None:
        return ""
    return f"₹{Decimal(value):,.2f}"

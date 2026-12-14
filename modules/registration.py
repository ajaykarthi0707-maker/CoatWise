"""Public registration for Manufacturers, Distributors and Dealers.

Admin accounts can never be created here - see the ``create-admin`` command
in app.py.
"""
import re

import pymysql
from email_validator import EmailNotValidError, validate_email
from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user
from werkzeug.security import generate_password_hash

from database.db import execute, query_one
from modules.role_management import (
    BUSINESS_ROLES,
    STATUS_PENDING,
    dashboard_url_for,
    normalize_role,
)

registration_bp = Blueprint("registration", __name__)

REGISTRATION_SUCCESS_MESSAGE = (
    "Your registration has been submitted successfully. "
    "Please wait for administrator approval."
)

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
_PHONE_PATTERN = re.compile(r"^\+?\d{10,15}$")
_PHONE_SEPARATORS = re.compile(r"[\s\-().]")


# --- Reusable validators -------------------------------------------------------
def clean_email(value):
    """Return the normalized e-mail address, or None when it is not valid."""
    value = (value or "").strip()
    if not value or len(value) > 255:
        return None
    try:
        result = validate_email(value, check_deliverability=False)
    except EmailNotValidError:
        return None
    return result.normalized.lower()


def clean_phone(value):
    """Return the phone number as digits (optional leading +), or None."""
    digits = _PHONE_SEPARATORS.sub("", (value or "").strip())
    return digits if _PHONE_PATTERN.match(digits) else None


def password_problem(password):
    """Return an error message when the password is too weak, else None."""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"Password must be at least {PASSWORD_MIN_LENGTH} characters long."
    if len(password) > PASSWORD_MAX_LENGTH:
        return f"Password must be at most {PASSWORD_MAX_LENGTH} characters long."
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        return "Password must contain at least one letter and one number."
    return None


def validate_registration(form):
    """Validate the registration form. Returns (cleaned_data, errors_by_field)."""
    errors = {}
    data = {
        "full_name": (form.get("full_name") or "").strip(),
        "company_name": (form.get("company_name") or "").strip(),
        "company_address": (form.get("company_address") or "").strip(),
    }
    password = form.get("password") or ""
    confirm_password = form.get("confirm_password") or ""

    if not data["full_name"]:
        errors["full_name"] = "Full name is required."
    elif len(data["full_name"]) > 120:
        errors["full_name"] = "Full name must be at most 120 characters."

    if not data["company_name"]:
        errors["company_name"] = "Company name is required."
    elif len(data["company_name"]) > 150:
        errors["company_name"] = "Company name must be at most 150 characters."

    if not (form.get("email") or "").strip():
        errors["email"] = "Email address is required."
    else:
        data["email"] = clean_email(form.get("email"))
        if not data["email"]:
            errors["email"] = "Please enter a valid email address."

    if not (form.get("phone") or "").strip():
        errors["phone"] = "Phone number is required."
    else:
        data["phone"] = clean_phone(form.get("phone"))
        if not data["phone"]:
            errors["phone"] = (
                "Please enter a valid phone number (10 to 15 digits, "
                "optionally starting with +)."
            )

    if not data["company_address"]:
        errors["company_address"] = "Company address is required."
    elif len(data["company_address"]) > 500:
        errors["company_address"] = "Company address must be at most 500 characters."

    if not password:
        errors["password"] = "Password is required."
    else:
        problem = password_problem(password)
        if problem:
            errors["password"] = problem

    if not confirm_password:
        errors["confirm_password"] = "Please confirm your password."
    elif password != confirm_password:
        errors["confirm_password"] = "Password and confirm password do not match."

    role = normalize_role(form.get("role"))
    if not (form.get("role") or "").strip():
        errors["role"] = "Please select your business role."
    elif role not in BUSINESS_ROLES:
        # Covers ADMIN and anything else posted by a tampered form.
        errors["role"] = "Please select a valid business role."
    else:
        data["role"] = role

    data["password"] = password
    return data, errors


# --- Routes ----------------------------------------------------------------------
@registration_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(dashboard_url_for(current_user.role))

    errors = {}
    if request.method == "POST":
        data, errors = validate_registration(request.form)

        if not errors and query_one(
            "SELECT id FROM users WHERE email = %s", (data["email"],)
        ):
            errors["email"] = "An account with this email address already exists."

        if not errors:
            try:
                execute(
                    "INSERT INTO users (full_name, company_name, email, phone, "
                    "company_address, password_hash, role, account_status) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        data["full_name"],
                        data["company_name"],
                        data["email"],
                        data["phone"],
                        data["company_address"],
                        generate_password_hash(data["password"]),
                        data["role"],
                        STATUS_PENDING,
                    ),
                )
            except pymysql.err.IntegrityError:
                # Two simultaneous sign-ups with the same address: the UNIQUE
                # constraint is the final guard.
                errors["email"] = "An account with this email address already exists."
            else:
                flash(REGISTRATION_SUCCESS_MESSAGE, "success")
                return redirect(url_for("auth.login"))

        if errors:
            # Each message is shown beside its field; this is the summary.
            flash("Please correct the highlighted fields and try again.", "danger")

    status = 400 if errors else 200
    return (
        render_template("register.html", errors=errors, form=request.form),
        status,
    )

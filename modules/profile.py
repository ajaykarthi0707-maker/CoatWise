"""Profile pages for every signed-in user: view, edit and change password.

A user can edit only their own name and phone number. The email address,
company details, role and account status are never read from these forms, so
posting extra fields cannot change them.
"""
from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required, login_user
from werkzeug.security import check_password_hash, generate_password_hash

from database.db import execute, query_one
from modules.activity import (
    ACTION_PASSWORD_CHANGED,
    ACTION_PROFILE_UPDATED,
    log_activity,
    recent_for_user,
)
from modules.authentication import User
from modules.registration import clean_phone, password_problem

profile_bp = Blueprint("profile", __name__, url_prefix="/profile")


def _my_row():
    return query_one("SELECT * FROM users WHERE id = %s", (current_user.id,))


@profile_bp.route("")
@login_required
def view():
    return render_template(
        "profile/profile.html",
        activities=recent_for_user(current_user.id, current_user.created_at),
    )


@profile_bp.route("/edit", methods=["GET", "POST"])
@login_required
def edit():
    errors = {}
    form = {"full_name": current_user.full_name, "phone": current_user.phone}

    if request.method == "POST":
        form = {
            "full_name": (request.form.get("full_name") or "").strip(),
            "phone": (request.form.get("phone") or "").strip(),
        }
        phone = clean_phone(form["phone"])

        if not form["full_name"]:
            errors["full_name"] = "Full name is required."
        elif len(form["full_name"]) > 120:
            errors["full_name"] = "Full name must be at most 120 characters."
        if not form["phone"]:
            errors["phone"] = "Phone number is required."
        elif phone is None:
            errors["phone"] = (
                "Please enter a valid phone number (10 to 15 digits, "
                "optionally starting with +)."
            )

        if not errors:
            affected, _ = execute(
                "UPDATE users SET full_name = %s, phone = %s WHERE id = %s",
                (form["full_name"], phone, current_user.id),
            )
            if affected:
                log_activity(current_user.id, ACTION_PROFILE_UPDATED)
            flash("Your profile has been updated.", "success")
            return redirect(url_for("profile.view"))

        flash("Please correct the highlighted fields and try again.", "danger")

    return (
        render_template("profile/edit.html", form=form, errors=errors),
        400 if errors else 200,
    )


@profile_bp.route("/password", methods=["GET", "POST"])
@login_required
def change_password():
    errors = {}

    if request.method == "POST":
        current_password = request.form.get("current_password") or ""
        new_password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""
        row = _my_row()

        if not check_password_hash(row["password_hash"], current_password):
            errors["current_password"] = "Your current password is incorrect."
        problem = password_problem(new_password)
        if problem:
            errors["password"] = problem
        elif new_password == current_password:
            errors["password"] = "The new password must be different from the current one."
        if new_password != confirm_password:
            errors["confirm_password"] = "Password and confirm password do not match."

        if not errors:
            execute(
                "UPDATE users SET password_hash = %s WHERE id = %s",
                (generate_password_hash(new_password), current_user.id),
            )
            log_activity(current_user.id, ACTION_PASSWORD_CHANGED)
            # Sessions are bound to the password, so every other device is now
            # signed out. Sign this browser in again so the user can carry on.
            remembered = current_app.config["REMEMBER_COOKIE_NAME"] in request.cookies
            login_user(User(_my_row()), remember=remembered)
            flash(
                "Your password has been changed. Other devices have been signed out.",
                "success",
            )
            return redirect(url_for("profile.view"))

        flash("Please correct the highlighted fields and try again.", "danger")

    return (
        render_template("profile/change_password.html", errors=errors),
        400 if errors else 200,
    )

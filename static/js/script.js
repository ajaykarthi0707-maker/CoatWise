/* CoatWise - client-side helpers.
   These only improve the experience; every rule is enforced again on the server. */
(function () {
    "use strict";

    // --- Show / hide password ------------------------------------------------
    document.querySelectorAll("[data-toggle-password]").forEach(function (button) {
        button.addEventListener("click", function () {
            var input = document.getElementById(button.dataset.togglePassword);
            if (!input) {
                return;
            }
            var reveal = input.type === "password";
            input.type = reveal ? "text" : "password";
            button.setAttribute("aria-pressed", String(reveal));
            button.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
            var icon = button.querySelector("i");
            if (icon) {
                icon.classList.toggle("bi-eye", !reveal);
                icon.classList.toggle("bi-eye-slash", reveal);
            }
        });
    });

    // --- "Confirm password" must match -----------------------------------------
    function checkMatch(confirmInput) {
        var source = document.getElementById(confirmInput.dataset.match);
        var mismatch = source && confirmInput.value !== source.value;
        confirmInput.setCustomValidity(mismatch ? "Passwords do not match." : "");
    }

    document.querySelectorAll("[data-match]").forEach(function (confirmInput) {
        var source = document.getElementById(confirmInput.dataset.match);
        confirmInput.addEventListener("input", function () {
            checkMatch(confirmInput);
        });
        if (source) {
            source.addEventListener("input", function () {
                checkMatch(confirmInput);
            });
        }
    });

    // --- Bootstrap validation styling -------------------------------------------
    document.querySelectorAll("form.needs-validation").forEach(function (form) {
        form.addEventListener("submit", function (event) {
            form.querySelectorAll("[data-match]").forEach(checkMatch);
            if (!form.checkValidity()) {
                event.preventDefault();
                event.stopPropagation();
            }
            form.classList.add("was-validated");
        });

        // Clear a server-side error as soon as the field is edited.
        form.querySelectorAll(".is-invalid").forEach(function (field) {
            field.addEventListener("input", function () {
                field.classList.remove("is-invalid");
            });
        });
    });

    // --- Admin: confirm destructive actions, auto-submit role changes -----------
    document.querySelectorAll("[data-confirm]").forEach(function (button) {
        button.addEventListener("click", function (event) {
            if (!window.confirm(button.dataset.confirm)) {
                event.preventDefault();
            }
        });
    });

    document.querySelectorAll("select[data-autosubmit]").forEach(function (select) {
        var original = select.value;
        select.addEventListener("change", function () {
            var label = select.options[select.selectedIndex].text;
            if (window.confirm("Change this user's role to " + label + "?")) {
                select.form.submit();
            } else {
                select.value = original;
            }
        });
    });
})();

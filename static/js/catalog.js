/* CoatWise - Phase 3 page helpers (products, formulations, raw materials).
   They only improve the experience: every rule, including unit compatibility,
   is checked again on the server. */
(function () {
    "use strict";

    // --- Loading indicator: a button marked data-loading shows a spinner once
    //     its form is really being submitted. script.js (loaded first) cancels
    //     the submit of an invalid form, so such forms never show a spinner.
    document.querySelectorAll("form").forEach(function (form) {
        form.addEventListener("submit", function (event) {
            if (event.defaultPrevented) {
                return;
            }
            var button = event.submitter && event.submitter.matches("[data-loading]")
                ? event.submitter
                : form.querySelector("button[type=submit][data-loading]");
            if (button) {
                button.classList.add("cw-loading");
                button.setAttribute("aria-busy", "true");
            }
        });
    });

    // --- Filter selects apply as soon as they change.
    document.querySelectorAll("select[data-filter-submit]").forEach(function (select) {
        select.addEventListener("change", function () {
            select.form.requestSubmit ? select.form.requestSubmit() : select.form.submit();
        });
    });

    // --- Formulation ingredient rows ---------------------------------------------
    var body = document.querySelector("[data-ingredient-body]");
    var template = document.querySelector("[data-ingredient-template]");
    if (!body || !template) {
        return;
    }
    var counter = body.querySelectorAll("[data-ingredient-row]").length;

    // Offer only units of the same kind as the chosen material (kg/g, L/ml, pcs).
    function syncUnits(row) {
        var material = row.querySelector("[data-material-select]");
        var unit = row.querySelector("[data-unit-select]");
        var option = material.options[material.selectedIndex];
        var kind = option ? option.dataset.kind : "";
        Array.prototype.forEach.call(unit.options, function (o) {
            var allowed = !kind || o.dataset.kind === kind;
            o.hidden = !allowed;
            o.disabled = !allowed;
        });
        var current = unit.options[unit.selectedIndex];
        if (kind && (!current || current.dataset.kind !== kind)) {
            unit.value = option.dataset.unit;
        }
    }

    function wire(row) {
        row.querySelector("[data-material-select]").addEventListener("change", function () {
            syncUnits(row);
        });
        row.querySelector("[data-remove-row]").addEventListener("click", function () {
            if (body.querySelectorAll("[data-ingredient-row]").length > 1) {
                row.remove();
            } else {  // keep one (empty) row
                row.querySelectorAll("input").forEach(function (i) { i.value = ""; });
                row.querySelector("[data-material-select]").value = "";
                syncUnits(row);
            }
        });
        syncUnits(row);
    }

    body.querySelectorAll("[data-ingredient-row]").forEach(wire);

    document.querySelector("[data-add-row]").addEventListener("click", function () {
        var row = template.content.firstElementChild.cloneNode(true);
        var suffix = "n" + (counter++);
        row.querySelectorAll("[id], label[for]").forEach(function (el) {
            if (el.id) { el.id = el.id.replace("__i__", suffix); }
            if (el.htmlFor) { el.htmlFor = el.htmlFor.replace("__i__", suffix); }
        });
        body.appendChild(row);
        wire(row);
        row.querySelector("[data-material-select]").focus();
    });

    // Batch unit: only units of the same kind as the chosen product.
    var product = document.querySelector("[data-product-select]");
    var batchUnit = document.getElementById("batch_unit");
    if (product && batchUnit) {
        var syncBatch = function () {
            var option = product.options[product.selectedIndex];
            var kind = option ? option.dataset.kind : "";
            Array.prototype.forEach.call(batchUnit.options, function (o) {
                if (!o.value) { return; }
                var unitKind = { kg: "mass", g: "mass", L: "volume", ml: "volume", pcs: "count" }[o.value];
                o.hidden = o.disabled = Boolean(kind) && unitKind !== kind;
            });
            if (batchUnit.selectedOptions[0] && batchUnit.selectedOptions[0].disabled) {
                batchUnit.value = "";
            }
        };
        product.addEventListener("change", syncBatch);
        syncBatch();
    }
})();

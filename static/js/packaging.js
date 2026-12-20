/* Paint Packaging: live bucket requirement calculator.

   Used on the Packaging page (form[data-bucket-calc][data-unpacked]: the batch's
   unpacked litres) and on the production completion form
   (form[data-bucket-calc][data-quantity-input]: the "total quantity produced"
   field). It shows the totals and warnings as the manufacturer types and stops a
   submission whose bucket capacity is more than the quantity available. The
   server checks everything again; this is only for convenience. */
(function () {
    "use strict";
    var form = document.querySelector("form[data-bucket-calc]");
    if (!form) { return; }
    var inputs = form.querySelectorAll("input[data-size]");
    var quantityInput = form.getAttribute("data-quantity-input")
        ? document.getElementById(form.getAttribute("data-quantity-input")) : null;
    var toLitres = form.getAttribute("data-quantity-unit") === "ml" ? 0.001 : 1;

    function fmt(n) {
        return (Math.round(n * 1000) / 1000).toLocaleString("en-IN", {maximumFractionDigits: 3});
    }
    function set(id, text) {
        var el = document.getElementById(id);
        if (el) { el.textContent = text; }
    }
    function badge(cls, text) {
        var span = document.createElement("span");
        span.className = "cw-status cw-status-" + cls;
        span.textContent = text;
        return span;
    }
    function available() {
        if (quantityInput) {
            var v = parseFloat(quantityInput.value);
            return isNaN(v) || v < 0 ? 0 : v * toLitres;
        }
        return parseFloat(form.getAttribute("data-unpacked")) || 0;
    }

    var state = {over: false, short: false, invalid: false, buckets: 0};

    function update() {
        var buckets = 0, capacity = 0, problems = [], invalid = false, short = false;
        var limit = available();
        inputs.forEach(function (input) {
            var size = parseInt(input.getAttribute("data-size"), 10);
            var stock = parseInt(input.getAttribute("data-available"), 10) || 0;
            var raw = input.value.trim();
            var count = raw === "" ? 0 : Number(raw);
            var cell = document.getElementById("check_" + size);
            if (!Number.isInteger(count) || count < 0) {
                input.classList.add("is-invalid");
                invalid = true;
                count = 0;
            } else {
                input.classList.remove("is-invalid");
            }
            buckets += count;
            capacity += count * size;
            set("cap_" + size, fmt(count * size) + " L");
            if (cell) {
                cell.textContent = "";
                if (count > stock) {
                    short = true;
                    cell.appendChild(badge("rejected", (count - stock).toLocaleString("en-IN") + " short"));
                    problems.push("Not enough empty " + size + " L buckets: " + stock + " in stock, " + count + " needed.");
                } else if (count > 0) {
                    cell.appendChild(badge("active", "Available"));
                }
            }
        });
        var over = capacity > limit + 1e-9;
        if (over) {
            problems.unshift("Total bucket capacity (" + fmt(capacity) + " L) exceeds available production quantity (" +
                             fmt(limit) + " L). Please reduce the bucket quantities.");
        }
        if (invalid) { problems.unshift("Enter whole numbers of buckets (0 or more)."); }
        var packed = over ? 0 : capacity;
        set("total_buckets", buckets.toLocaleString("en-IN") + " buckets");
        set("total_capacity", fmt(capacity) + " L");
        set("sum_capacity", fmt(capacity) + " L");
        set("sum_packed", fmt(packed) + " L");
        set("sum_remaining", fmt(Math.max(limit - packed, 0)) + " L");
        set("sum_buckets", buckets.toLocaleString("en-IN"));
        state = {over: over, short: short, invalid: invalid, buckets: buckets};

        var box = document.getElementById("pack-warnings");
        if (!box) { return; }
        // Keep the server's message until the figures change here.
        if (!problems.length && !box.getAttribute("data-js")) { return; }
        box.textContent = "";
        box.setAttribute("data-js", "1");
        if (problems.length) {
            var alert = document.createElement("div");
            alert.className = "alert alert-warning cw-alert mb-0";
            alert.setAttribute("role", "alert");
            var list = document.createElement("ul");
            list.className = "mb-0";
            problems.forEach(function (p) {
                var li = document.createElement("li");
                li.textContent = p;
                list.appendChild(li);
            });
            alert.appendChild(list);
            box.appendChild(alert);
        }
    }

    inputs.forEach(function (input) { input.addEventListener("input", update); });
    if (quantityInput) { quantityInput.addEventListener("input", update); }

    // Frontend validation: never send a capacity above the quantity, or bad numbers.
    // (On the Packaging page "Calculate & check stock" may still be sent to see the figures.)
    form.addEventListener("submit", function (event) {
        update();
        var checkOnly = event.submitter && event.submitter.value === "check";
        if (!checkOnly && (state.over || state.invalid || (quantityInput && state.buckets && !quantityInput.value.trim()))) {
            event.preventDefault();
            event.stopImmediatePropagation();
            if (quantityInput && state.buckets && !quantityInput.value.trim()) {
                quantityInput.classList.add("is-invalid");
                quantityInput.focus();
            }
            var box = document.getElementById("pack-warnings");
            if (box) { box.scrollIntoView({block: "center"}); }
        }
    }, true);
    if (quantityInput || Array.prototype.some.call(inputs, function (i) { return i.value.trim() !== ""; })) {
        update();
    }
})();

/* CoatWise - Phase 6 order form: line totals and order total while typing.
   Only a convenience: prices, stock and quantities are checked on the server. */
(function () {
    "use strict";

    var form = document.querySelector("[data-order-form]");
    if (!form) {
        return;
    }
    var money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
    var inputs = form.querySelectorAll("[data-order-qty]");
    var total = form.querySelector("[data-order-total]");

    function update() {
        var sum = 0;
        inputs.forEach(function (input) {
            var cell = input.closest("tr").querySelector("[data-order-line]");
            var packs = Number(input.value);
            var valid = input.value === "" || (Number.isInteger(packs) && packs >= 0 &&
                packs <= Number(input.max));
            input.classList.toggle("is-invalid", !valid);
            if (valid && packs > 0) {
                var line = packs * Number(input.dataset.price);
                sum += line;
                cell.textContent = money.format(line);
            } else {
                cell.textContent = "—";
            }
        });
        total.textContent = sum > 0 ? money.format(sum) : "—";
    }

    inputs.forEach(function (input) {
        input.addEventListener("input", update);
    });
    update();
})();

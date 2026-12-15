/* CoatWise - Phase 4 production batch form.
   Lists only the chosen product's formulation and units of the product's kind
   (mass, volume or pieces). Every rule is checked again on the server. */
(function () {
    "use strict";

    var product = document.querySelector("[data-batch-product]");
    var formulation = document.querySelector("[data-batch-formulation]");
    var unit = document.querySelector("[data-batch-unit]");
    if (!product || !formulation) {
        return;
    }

    function sync() {
        var option = product.options[product.selectedIndex];
        var productId = product.value;
        var kind = option ? option.dataset.kind : "";

        Array.prototype.forEach.call(formulation.options, function (o) {
            if (!o.value) { return; }
            o.hidden = o.disabled = Boolean(productId) && o.dataset.product !== productId;
        });
        var chosen = formulation.options[formulation.selectedIndex];
        if (chosen && chosen.disabled) {
            formulation.value = "";
        }
        // Exactly one active formulation per product: pick it.
        if (productId && !formulation.value) {
            var matches = Array.prototype.filter.call(formulation.options, function (o) {
                return o.value && !o.disabled;
            });
            if (matches.length === 1) {
                formulation.value = matches[0].value;
            }
        }

        if (unit) {
            Array.prototype.forEach.call(unit.options, function (o) {
                if (!o.value) { return; }
                o.hidden = o.disabled = Boolean(kind) && o.dataset.kind !== kind;
            });
            if (unit.selectedOptions[0] && unit.selectedOptions[0].disabled) {
                unit.value = "";
            }
        }
    }

    product.addEventListener("change", sync);
    sync();
})();

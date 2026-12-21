/* Return request form: a product's quantity, type and reason are sent only when
   the product is selected, and the form needs at least one selected product.
   The server checks the same rules again. */
(function () {
    "use strict";
    var form = document.querySelector("[data-return-form]");
    if (!form) { return; }
    var boxes = form.querySelectorAll('input[name="items"]');

    function sync(box) {
        var row = box.closest("tr");
        row.querySelectorAll("input:not([type=checkbox]), select").forEach(function (field) {
            field.disabled = !box.checked;
        });
        var qty = row.querySelector('input[type="number"]');
        if (qty) { qty.required = box.checked; }
    }

    boxes.forEach(function (box) {
        sync(box);
        box.addEventListener("change", function () { sync(box); });
    });

    form.addEventListener("submit", function (event) {
        var picked = Array.prototype.some.call(boxes, function (b) { return b.checked; });
        var note = form.querySelector("[data-return-none]");
        if (!picked) {
            event.preventDefault();
            event.stopImmediatePropagation();
            if (!note) {
                note = document.createElement("div");
                note.className = "alert alert-danger py-2";
                note.setAttribute("role", "alert");
                note.setAttribute("data-return-none", "");
                note.textContent = "Select at least one product to return.";
                form.insertBefore(note, form.firstElementChild.nextSibling);
            }
            note.scrollIntoView({block: "center"});
        } else if (note) {
            note.remove();
        }
    }, true);
}());

/* Razorpay Checkout for one CoatWise payment.
   The browser only passes Razorpay's answer to the server; the server checks the
   signature and the payment with Razorpay before anything is marked paid. */
(function () {
    "use strict";
    var holder = document.getElementById("cw-pay");
    if (!holder || typeof window.Razorpay !== "function") { return; }
    var options = JSON.parse(holder.getAttribute("data-options"));
    var statusUrl = holder.getAttribute("data-status-url");
    var finished = false;

    function submit(formId, values) {
        var form = document.getElementById(formId);
        Object.keys(values).forEach(function (name) {
            form.querySelector('[name="' + name + '"]').value = values[name] || "";
        });
        form.submit();
    }

    options.handler = function (response) {
        finished = true;
        submit("cw-pay-verify", {
            razorpay_payment_id: response.razorpay_payment_id,
            razorpay_order_id: response.razorpay_order_id,
            razorpay_signature: response.razorpay_signature
        });
    };
    options.modal = {
        ondismiss: function () { if (!finished) { window.location.href = statusUrl; } }
    };

    var checkout = new window.Razorpay(options);
    checkout.on("payment.failed", function (response) {
        finished = true;
        var error = (response && response.error) || {};
        submit("cw-pay-failed", { reason: error.description || "The payment failed." });
    });
    document.getElementById("cw-pay-open").addEventListener("click", function () { checkout.open(); });
    checkout.open();
}());

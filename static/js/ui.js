/* CoatWise - interface helpers (presentation only).
   Toast messages, confirmation dialogs, the logout confirmation, button
   loading states, the page-loading bar and chart skeletons. Nothing here
   changes what is sent to the server: every action still goes through the
   same form and the same server checks. Without JavaScript the pages work as
   before (plain messages, direct submit). */
(function () {
    "use strict";

    var CW = window.CW = window.CW || {};
    var bs = window.bootstrap;

    // --- Page-loading bar ---------------------------------------------------------------
    var bar = document.createElement("div");
    bar.className = "cw-progress";
    bar.setAttribute("aria-hidden", "true");
    document.body.appendChild(bar);
    var barTimer = null, showTimer = null;

    CW.progress = {
        // The bar appears only when a page takes longer than 250 ms, so quick
        // module switches do not flash a loading bar.
        start: function () {
            clearTimeout(showTimer);
            showTimer = setTimeout(function () {
                bar.classList.remove("cw-progress-done");
                bar.classList.add("cw-progress-active");
            }, 250);
            clearTimeout(barTimer);
            barTimer = setTimeout(CW.progress.done, 15000);  // never spin forever
        },
        done: function () {
            clearTimeout(showTimer);
            clearTimeout(barTimer);
            if (!bar.classList.contains("cw-progress-active")) { return; }
            bar.classList.add("cw-progress-done");
            setTimeout(function () {
                bar.classList.remove("cw-progress-active", "cw-progress-done");
            }, 350);
        }
    };

    // Files (PDF, Excel, images...) download without leaving the page.
    var FILE_LINK = /\.(pdf|xlsx|csv|sql|png|jpe?g|webp)(\?|#|$)|\/(invoice|receipt|attachment|image)(\?|#|$)|\/backups\//i;

    document.addEventListener("click", function (event) {
        var link = event.target.closest("a[href]");
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey ||
                event.ctrlKey || event.shiftKey || event.altKey) { return; }
        var href = link.getAttribute("href");
        if (!href || href.charAt(0) === "#" || link.target === "_blank" ||
                link.hasAttribute("download") || link.hasAttribute("data-bs-toggle") ||
                FILE_LINK.test(href) || link.origin !== window.location.origin) { return; }
        CW.progress.start();
    });

    // --- Toast messages (the server's flash messages) ------------------------------------
    document.querySelectorAll(".cw-toast").forEach(function (el) {
        if (!bs) { return; }
        var delay = el.classList.contains("cw-toast-danger") ? 9000 : 5500;
        bs.Toast.getOrCreateInstance(el, { autohide: true, delay: delay }).show();
    });

    // --- Confirmation dialog (replaces the browser's confirm box) --------------------------
    var dialog = null;
    function buildDialog() {
        var root = document.createElement("div");
        root.className = "modal fade cw-confirm";
        root.tabIndex = -1;
        root.setAttribute("aria-hidden", "true");
        root.setAttribute("aria-labelledby", "cwConfirmTitle");
        root.innerHTML =
            '<div class="modal-dialog modal-dialog-centered"><div class="modal-content">' +
            '<div class="modal-body"><div class="cw-confirm-icon"><i class="bi bi-question-lg" aria-hidden="true"></i></div>' +
            '<h2 class="h5 mb-2" id="cwConfirmTitle"></h2><p class="mb-0 cw-confirm-text"></p></div>' +
            '<div class="modal-footer"><button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Cancel</button>' +
            '<button type="button" class="btn cw-confirm-yes"></button></div></div></div>';
        document.body.appendChild(root);
        return root;
    }

    /* CW.confirm({title, message, confirmText, danger}) -> Promise<boolean> */
    CW.confirm = function (options) {
        if (!bs) { return Promise.resolve(window.confirm(options.message)); }
        dialog = dialog || buildDialog();
        dialog.querySelector("#cwConfirmTitle").textContent = options.title || "Please confirm";
        dialog.querySelector(".cw-confirm-text").textContent = options.message || "";
        var yes = dialog.querySelector(".cw-confirm-yes");
        yes.textContent = options.confirmText || "Confirm";
        yes.className = "btn cw-confirm-yes " + (options.danger ? "btn-danger" : "cw-btn-primary");
        var modal = bs.Modal.getOrCreateInstance(dialog);
        return new Promise(function (resolve) {
            var answered = false;
            function onYes() { answered = true; modal.hide(); }
            function onHidden() {
                yes.removeEventListener("click", onYes);
                dialog.removeEventListener("hidden.bs.modal", onHidden);
                resolve(answered);
            }
            yes.addEventListener("click", onYes);
            dialog.addEventListener("hidden.bs.modal", onHidden);
            modal.show();
        });
    };

    // --- Logout confirmation --------------------------------------------------------------
    var logoutModal = document.getElementById("cwLogoutModal");
    var pendingLogout = null;
    if (logoutModal && bs) {
        document.querySelectorAll("form[data-logout]").forEach(function (form) {
            form.addEventListener("submit", function (event) {
                if (form.dataset.confirmed) { return; }
                event.preventDefault();
                pendingLogout = form;
                bs.Modal.getOrCreateInstance(logoutModal).show();
            });
        });
        logoutModal.querySelector("[data-logout-confirm]").addEventListener("click", function () {
            if (!pendingLogout) { return; }
            var button = this;
            busy(button, "Logging out…");
            pendingLogout.dataset.confirmed = "1";
            CW.progress.start();
            pendingLogout.submit();  // the existing logout form and handler
        });
        logoutModal.addEventListener("hidden.bs.modal", function () {
            if (pendingLogout && !pendingLogout.dataset.confirmed) { pendingLogout = null; }
        });
    }

    // --- Button loading states and duplicate-click protection --------------------------------
    function busy(button, label) {
        if (!button || button.classList.contains("cw-busy")) { return; }
        button.dataset.cwOriginal = button.innerHTML;
        button.classList.add("cw-busy");
        button.setAttribute("aria-busy", "true");
        var spinner = '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>';
        if (label) {
            button.innerHTML = spinner + '<span></span>';
            button.lastChild.textContent = label;
        } else {
            button.insertAdjacentHTML("afterbegin", spinner);
        }
        // Disable after the browser has read the button's name/value for the request.
        setTimeout(function () { button.disabled = true; }, 0);
    }
    CW.busy = busy;

    function idle(form) {
        delete form.dataset.cwSubmitting;
        form.querySelectorAll(".cw-busy").forEach(function (button) {
            button.innerHTML = button.dataset.cwOriginal;
            button.classList.remove("cw-busy");
            button.removeAttribute("aria-busy");
            button.disabled = false;
        });
    }

    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (event.defaultPrevented || form.hasAttribute("data-no-loading")) { return; }
        if (form.dataset.cwSubmitting) {  // a second click while the first is processing
            event.preventDefault();
            return;
        }
        form.dataset.cwSubmitting = "1";
        var button = event.submitter ||
            form.querySelector("button[type=submit], button:not([type]), input[type=submit]");
        if (button && button.tagName === "BUTTON") { busy(button); }
        var method = (form.getAttribute("method") || "get").toLowerCase();
        var action = form.getAttribute("action") || "";
        if (!FILE_LINK.test(action)) { CW.progress.start(); }
        // A download or a slow answer: give the button back after a while.
        setTimeout(function () { idle(form); CW.progress.done(); }, method === "get" ? 8000 : 20000);
    });

    // Coming back with the browser's Back button: nothing is still "processing".
    window.addEventListener("pageshow", function () {
        document.querySelectorAll("form[data-cw-submitting]").forEach(idle);
        document.querySelectorAll("form[data-logout]").forEach(function (f) { delete f.dataset.confirmed; });
        CW.progress.done();
    });

    // --- No chart hover while scrolling ------------------------------------------------------------
    // Charts slide under a still cursor while the page scrolls; their tooltips would pop in and
    // out on every frame (seen as flicker). Charts ignore the pointer until scrolling stops.
    var scrollIdle = null;
    window.addEventListener("scroll", function () {
        if (!document.querySelector("canvas")) { return; }
        document.documentElement.classList.add("cw-scrolling");
        clearTimeout(scrollIdle);
        scrollIdle = setTimeout(function () {
            document.documentElement.classList.remove("cw-scrolling");
        }, 150);
    }, { passive: true });

    // --- Chart skeletons: shown until the chart has been drawn ----------------------------------
    window.addEventListener("load", function () {
        document.querySelectorAll(".cw-chart-box").forEach(function (box) {
            if (!window.Chart) {
                box.classList.add("cw-chart-failed");
                box.setAttribute("data-message", "The chart could not be loaded. Check your connection and refresh the page.");
            }
            box.classList.add("cw-chart-ready");
        });
    });
})();

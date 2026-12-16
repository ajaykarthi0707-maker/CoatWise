/* CoatWise - Reports & Analytics (Phase 7).
   Charts: every figure comes from the page (data-report-chart), which the
   server fills from MySQL; nothing is calculated or invented here.
   Tables: search, sorting and pagination of the rows already on the page. */
(function () {
    "use strict";

    var PAGE_SIZE = 15;
    var css = getComputedStyle(document.documentElement);
    function token(name) { return css.getPropertyValue(name).trim(); }
    var palette = [token("--cw-navy-600"), token("--cw-teal-dark"), "#d99a00", "#c0392b",
                   token("--cw-grey-400"), "#6c5ce7", token("--cw-teal"), "#e67e22",
                   token("--cw-navy-800"), "#16a085"];
    var rupees = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
    var numbers = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 3 });

    // --- Date range: picking a date selects "Custom range" ---------------------------------
    document.querySelectorAll("[data-report-filter]").forEach(function (form) {
        var select = form.querySelector("[name=period]");
        form.querySelectorAll("input[type=date]").forEach(function (input) {
            input.addEventListener("change", function () { select.value = "custom"; });
        });
    });

    // --- Charts -----------------------------------------------------------------------------
    function datasets(config, data) {
        var round = config.type === "pie" || config.type === "doughnut";
        return data.datasets.map(function (ds, i) {
            var color = palette[i % palette.length];
            var set = { label: ds.label, data: ds.data };
            if (round) {
                set.backgroundColor = ds.data.map(function (_, j) { return palette[j % palette.length]; });
                set.borderColor = token("--cw-white");
            } else if (config.type === "line" || config.type === "area") {
                set.borderColor = color;
                set.backgroundColor = color + "33";
                set.fill = config.type === "area";
                set.tension = 0.3;
                set.pointRadius = data.labels.length > 40 ? 0 : 3;
            } else {
                set.backgroundColor = color;
                set.borderRadius = 4;
                set.maxBarThickness = 22;
            }
            return set;
        });
    }

    function options(config, data) {
        var round = config.type === "pie" || config.type === "doughnut";
        var format = function (v) { return config.money ? rupees.format(v) : numbers.format(v); };
        var opts = {
            responsive: true,
            maintainAspectRatio: false,
            animation: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
            interaction: round ? { mode: "nearest", intersect: true }
                               : { mode: "index", intersect: false },
            layout: { padding: { top: 4, right: 8 } },
            plugins: {
                legend: { display: round || data.datasets.length > 1, position: "bottom",
                          labels: { boxWidth: 10, boxHeight: 10, usePointStyle: true,
                                    pointStyle: "circle", padding: 16,
                                    font: { weight: "500" } } },
                tooltip: {
                    backgroundColor: token("--cw-navy-800"), padding: 12, cornerRadius: 8,
                    titleFont: { weight: "600", size: 13 }, bodyFont: { size: 12 },
                    boxPadding: 6, usePointStyle: true,
                    callbacks: { label: function (ctx) {
                        var value = round ? ctx.raw : ctx.parsed[config.type === "hbar" ? "x" : "y"];
                        var text = (ctx.dataset.label ? ctx.dataset.label + ": " : "") + format(value);
                        if (round) {  // share of the whole, from the same figures
                            var total = ctx.dataset.data.reduce(function (a, b) { return a + Number(b || 0); }, 0);
                            if (total > 0) { text += " (" + Math.round(Number(value) / total * 100) + "%)"; }
                        }
                        return text;
                    } }
                }
            }
        };
        if (round && config.type === "doughnut") { opts.cutout = "62%"; }
        if (!round) {
            var valueAxis = config.type === "hbar" ? "x" : "y";
            var categoryAxis = valueAxis === "x" ? "y" : "x";
            opts.indexAxis = config.type === "hbar" ? "y" : "x";
            opts.scales = {};
            var whole = !config.money && data.datasets.every(function (ds) {
                return ds.data.every(function (v) { return Number.isInteger(v); });
            });
            opts.scales[valueAxis] = { beginAtZero: true, stacked: config.stacked,
                                       ticks: { callback: format, precision: whole ? 0 : undefined },
                                       grid: { color: token("--cw-grey-100") },
                                       border: { display: false },
                                       title: { display: !!config.money, text: "Amount (\u20b9)",
                                                font: { weight: "600" } } };
            opts.scales[categoryAxis] = { stacked: config.stacked, grid: { display: false },
                                          ticks: { autoSkip: true, maxRotation: 0 } };
            if (config.type === "hbar") {  // long product names: shorten, full name in the tooltip
                opts.scales.y.ticks.callback = function (value) {
                    var label = String(this.getLabelForValue(value));
                    return label.length > 26 ? label.slice(0, 25) + "\u2026" : label;
                };
            }
        }
        return opts;
    }

    function draw(canvas) {
        var config = JSON.parse(canvas.dataset.reportChart);
        var data = config.grains ? config.grains[config.grain] : config;
        var type = { hbar: "bar", area: "line" }[config.type] || config.type;
        var chart = new Chart(canvas, {
            type: type,
            data: { labels: data.labels, datasets: datasets(config, data) },
            options: options(config, data)
        });
        var panel = canvas.closest(".cw-panel");
        panel.querySelectorAll("[data-grain]").forEach(function (button) {
            button.addEventListener("click", function () {
                var next = config.grains[button.dataset.grain];
                chart.data.labels = next.labels;
                chart.data.datasets = datasets(config, next);
                chart.options = options(config, next);
                chart.update();
                panel.querySelectorAll("[data-grain]").forEach(function (b) {
                    b.classList.toggle("active", b === button);
                    b.setAttribute("aria-pressed", b === button ? "true" : "false");
                });
            });
        });
    }

    if (window.Chart) {
        Chart.defaults.font.family = token("--cw-font");
        Chart.defaults.font.size = 12;
        Chart.defaults.color = token("--cw-grey-600");
        document.querySelectorAll("canvas[data-report-chart]").forEach(draw);
    }

    // --- Tables -----------------------------------------------------------------------------
    document.querySelectorAll("[data-report-table]").forEach(function (box) {
        var tbody = box.querySelector("tbody");
        if (!tbody) { return; }
        var rows = Array.prototype.slice.call(tbody.rows);
        var shown = rows, page = 0;
        var pager = box.querySelector("[data-table-pager]");
        var info = box.querySelector("[data-pager-info]");
        var prev = box.querySelector("[data-pager-prev]");
        var next = box.querySelector("[data-pager-next]");
        var search = box.querySelector("[data-table-search]");

        function render() {
            var pages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
            page = Math.min(page, pages - 1);
            rows.forEach(function (r) { r.hidden = true; });
            shown.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE).forEach(function (r) {
                r.hidden = false;
            });
            pager.hidden = rows.length <= PAGE_SIZE && shown.length === rows.length;
            var first = shown.length ? page * PAGE_SIZE + 1 : 0;
            info.textContent = "Showing " + first + "-" + Math.min((page + 1) * PAGE_SIZE, shown.length) +
                " of " + shown.length + (shown.length !== rows.length ? " (filtered from " + rows.length + ")" : "");
            prev.disabled = page === 0;
            next.disabled = page >= pages - 1;
        }

        if (search) {
            search.addEventListener("input", function () {
                var term = search.value.trim().toLowerCase();
                shown = rows.filter(function (r) { return r.textContent.toLowerCase().indexOf(term) !== -1; });
                page = 0;
                render();
            });
        }
        prev.addEventListener("click", function () { page -= 1; render(); });
        next.addEventListener("click", function () { page += 1; render(); });

        box.querySelectorAll("[data-sort-col]").forEach(function (button) {
            button.addEventListener("click", function () {
                var col = Number(button.dataset.sortCol);
                var numeric = button.dataset.sortNum === "true";
                var ascending = button.dataset.dir !== "asc";
                box.querySelectorAll("[data-sort-col]").forEach(function (b) {
                    delete b.dataset.dir;
                    b.closest("th").removeAttribute("aria-sort");
                });
                button.dataset.dir = ascending ? "asc" : "desc";
                button.closest("th").setAttribute("aria-sort", ascending ? "ascending" : "descending");
                function key(row) {
                    var v = row.cells[col].dataset.sort;
                    return numeric ? (v === "" ? -Infinity : Number(v)) : v;
                }
                rows.sort(function (a, b) {
                    var x = key(a), y = key(b);
                    return (x < y ? -1 : x > y ? 1 : 0) * (ascending ? 1 : -1);
                });
                rows.forEach(function (r) { tbody.appendChild(r); });
                var visible = shown;
                shown = rows.filter(function (r) { return visible.indexOf(r) !== -1; });
                page = 0;
                render();
            });
        });
        render();
    });
})();

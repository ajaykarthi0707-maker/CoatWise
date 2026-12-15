/* CoatWise - dashboard charts (Admin and Manufacturer dashboards).
   Every number comes from the page itself (data-chart-values), which the
   server fills from MySQL. Nothing is generated here. */
(function () {
    "use strict";

    if (!window.Chart) {
        return;
    }

    var css = getComputedStyle(document.documentElement);
    function token(name) {
        return css.getPropertyValue(name).trim();
    }

    var tones = {
        navy: token("--cw-navy-600"),
        teal: token("--cw-teal-dark")
    };

    Chart.defaults.font.family = token("--cw-font");
    Chart.defaults.font.size = 12;
    Chart.defaults.color = token("--cw-grey-600");

    var rupees = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });

    function draw(canvas) {
        var values = JSON.parse(canvas.dataset.chartValues);
        var labels = JSON.parse(canvas.dataset.chartLabels);
        // data-chart-axis="x": vertical columns (e.g. months); default: horizontal bars.
        var vertical = canvas.dataset.chartAxis === "x";
        var money = canvas.hasAttribute("data-chart-money");
        var valueAxis = vertical ? "y" : "x";
        var categoryAxis = vertical ? "x" : "y";
        var scales = {};
        scales[valueAxis] = {
            beginAtZero: true,
            ticks: money ? { callback: function (v) { return rupees.format(v); } } : {},
            grid: { color: token("--cw-grey-100") },
            border: { display: false }
        };
        if (!money && values.every(function (v) { return Number.isInteger(v); })) {
            scales[valueAxis].ticks.precision = 0;
        }
        scales[categoryAxis] = {
            grid: { display: false },
            border: { color: token("--cw-grey-200") },
            ticks: { color: token("--cw-ink") }
        };

        new Chart(canvas, {
            type: "bar",
            data: {
                labels: labels,
                datasets: [{
                    label: canvas.dataset.chartSeries || "Users",
                    data: values,
                    backgroundColor: tones[canvas.dataset.chartTone] || tones.navy,
                    borderRadius: 4,
                    maxBarThickness: 18
                }]
            },
            options: {
                indexAxis: vertical ? "x" : "y",
                maintainAspectRatio: false,
                layout: { padding: { left: 6, right: 12 } },
                animation: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        backgroundColor: token("--cw-navy-800"),
                        displayColors: false,
                        padding: 10,
                        callbacks: money ? {
                            label: function (ctx) { return rupees.format(ctx.raw); }
                        } : {}
                    }
                },
                scales: scales
            }
        });
    }

    // Wait for the web font, so axis labels are measured at their final width.
    function drawAll() {
        document.querySelectorAll("canvas[data-chart-values]").forEach(draw);
    }
    if (document.fonts && document.fonts.ready) {
        document.fonts.ready.then(drawAll);
    } else {
        drawAll();
    }
})();

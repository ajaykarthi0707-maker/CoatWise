/* CoatWise - dashboard charts (Admin dashboard only).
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

    function draw(canvas) {
        var values = JSON.parse(canvas.dataset.chartValues);
        var labels = JSON.parse(canvas.dataset.chartLabels);

        new Chart(canvas, {
            type: "bar",
            data: {
                labels: labels,
                datasets: [{
                    label: "Users",
                    data: values,
                    backgroundColor: tones[canvas.dataset.chartTone] || tones.navy,
                    borderRadius: 4,
                    maxBarThickness: 18
                }]
            },
            options: {
                indexAxis: "y",
                maintainAspectRatio: false,
                layout: { padding: { left: 6, right: 12 } },
                animation: !window.matchMedia("(prefers-reduced-motion: reduce)").matches,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        backgroundColor: token("--cw-navy-800"),
                        displayColors: false,
                        padding: 10
                    }
                },
                scales: {
                    x: {
                        beginAtZero: true,
                        ticks: { precision: 0 },
                        grid: { color: token("--cw-grey-100") },
                        border: { display: false }
                    },
                    y: {
                        grid: { display: false },
                        border: { color: token("--cw-grey-200") },
                        ticks: { color: token("--cw-ink") }
                    }
                }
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

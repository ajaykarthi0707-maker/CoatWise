/* CoatWise - Phase 5 page helpers (quality control and product passports).
   They only improve the experience: limits are checked again on the server,
   which decides PASSED or FAILED. */
(function () {
    "use strict";

    function badge(kind) {
        if (kind === "PASS") {
            return '<span class="cw-status cw-status-qc-passed"><i class="bi bi-check-lg" aria-hidden="true"></i> Within limits</span>';
        }
        if (kind === "FAIL") {
            return '<span class="cw-status cw-status-qc-failed"><i class="bi bi-x-lg" aria-hidden="true"></i> Out of limits</span>';
        }
        return '<span class="cw-cell-sub">Not recorded</span>';
    }

    // --- Test form: show at once whether a value is within its limits ----------
    function judge(input) {
        var target = document.getElementById(input.dataset.qcTarget);
        if (!target) {
            return;
        }
        var kind = "";
        if (input.matches("[data-qc-verdict]")) {
            kind = input.value;
        } else if (input.value.trim() !== "" && !isNaN(Number(input.value))) {
            var value = Number(input.value);
            var min = input.dataset.min === "" ? null : Number(input.dataset.min);
            var max = input.dataset.max === "" ? null : Number(input.dataset.max);
            kind = (min !== null && value < min) || (max !== null && value > max) ? "FAIL" : "PASS";
        }
        target.innerHTML = badge(kind);
    }

    document.querySelectorAll("[data-qc-value], [data-qc-verdict]").forEach(function (input) {
        input.addEventListener("input", function () { judge(input); });
        input.addEventListener("change", function () { judge(input); });
    });

    // --- Parameter form: limits only for numeric parameters ---------------------
    var typeSelect = document.querySelector("[data-value-type]");
    if (typeSelect) {
        var limits = document.querySelector("[data-limits]");
        var note = document.querySelector("[data-passfail-note]");
        var sync = function () {
            var numeric = typeSelect.value === "NUMERIC";
            limits.hidden = !numeric;
            note.hidden = numeric;
            limits.querySelectorAll("input[type=number]").forEach(function (input) {
                input.disabled = !numeric;
            });
        };
        typeSelect.addEventListener("change", sync);
        sync();
    }

    // --- Print a passport -----------------------------------------------------------
    document.querySelectorAll("[data-print]").forEach(function (button) {
        button.addEventListener("click", function () { window.print(); });
    });

    // --- Scan a passport QR code (camera or photo) ------------------------------------
    // Decoding uses jsQR (pure JavaScript, loaded before this file), so it works
    // the same in every browser. The native BarcodeDetector API is not used:
    // Chrome and Edge do not provide it on Windows or Linux.
    var scanner = document.querySelector("[data-scanner]");
    var form = document.querySelector("[data-lookup-form]");
    if (!scanner || !form) {
        return;
    }
    var status = scanner.querySelector("[data-scan-status]");
    var video = scanner.querySelector("[data-scan-video]");
    var startButton = scanner.querySelector("[data-scan-start]");
    var stopButton = scanner.querySelector("[data-scan-stop]");
    var fileInput = scanner.querySelector("[data-scan-file]");
    var canvas = document.createElement("canvas");
    var context = canvas.getContext("2d", { willReadFrequently: true });
    var stream = null;
    var timer = null;
    var MAX_FILE_BYTES = 15 * 1024 * 1024;

    // What a CoatWise passport QR code can hold: the verification link
    // (.../verify/<32 hex characters>), the bare token, or a passport ID.
    var VERIFY_LINK = /\/verify\/([0-9a-f]{32})(?:[\/?#]|$)/;
    var TOKEN = /^[0-9a-f]{32}$/;
    var PASSPORT_ID = /^DPP-\d{3,}-\d{5,}$/i;

    function say(text, tone) {
        status.textContent = text;
        status.classList.toggle("text-danger", tone === "error");
    }

    if (typeof window.jsQR !== "function") {
        startButton.disabled = true;
        fileInput.disabled = true;
        say("The QR code reader could not be loaded (check the internet connection). " +
            "Type the passport ID instead.", "error");
        return;
    }

    function passportCode(text) {
        var value = (text || "").trim();
        if (VERIFY_LINK.test(value) || TOKEN.test(value) || PASSPORT_ID.test(value)) {
            return value;
        }
        return null;
    }

    function found(text) {
        var code = passportCode(text);
        if (!code) {
            say("A QR code was read, but it is not a CoatWise product passport code. " +
                "Check that you scanned the passport QR code on the label.", "error");
            return false;
        }
        stop();
        say("Passport QR code read. Verifying…");
        form.querySelector("[name=code]").value = code;
        form.submit();
        return true;
    }

    // Decode the QR code in a drawable source (video frame or image), drawn at
    // ``width`` × ``height`` on white so transparent backgrounds read as light.
    function decode(source, width, height, attempts) {
        canvas.width = width;
        canvas.height = height;
        context.fillStyle = "#ffffff";
        context.fillRect(0, 0, width, height);
        context.drawImage(source, 0, 0, width, height);
        var pixels = context.getImageData(0, 0, width, height);
        var result = window.jsQR(pixels.data, width, height, { inversionAttempts: attempts });
        return result ? result.data : null;
    }

    // --- Camera ---
    function stop() {
        if (timer) {
            window.clearTimeout(timer);
            timer = null;
        }
        if (stream) {
            stream.getTracks().forEach(function (track) { track.stop(); });
            stream = null;
        }
        video.srcObject = null;
        video.hidden = true;
        stopButton.hidden = true;
        startButton.hidden = false;
    }

    function scanFrame() {
        timer = null;
        if (!stream) {
            return;
        }
        if (video.readyState >= video.HAVE_CURRENT_DATA && video.videoWidth) {
            var scale = Math.min(1, 800 / video.videoWidth);
            var text = decode(video, Math.round(video.videoWidth * scale),
                              Math.round(video.videoHeight * scale), "dontInvert");
            if (text && found(text)) {
                return;
            }
        }
        timer = window.setTimeout(scanFrame, 150);
    }

    function cameraProblem(error) {
        var name = error && error.name;
        if (name === "NotAllowedError" || name === "SecurityError") {
            return "Camera access was blocked. Click the camera icon in the address bar, " +
                   "allow the camera for this site, then try again - or scan a photo instead.";
        }
        if (name === "NotFoundError" || name === "OverconstrainedError") {
            return "No camera was found on this device. Scan a photo of the QR code instead.";
        }
        if (name === "NotReadableError" || name === "AbortError") {
            return "The camera is in use by another application. Close it and try again.";
        }
        return "The camera could not be opened. Scan a photo of the QR code instead.";
    }

    startButton.addEventListener("click", function () {
        if (!window.isSecureContext) {
            say("Browsers allow the camera only on secure pages. Open CoatWise over HTTPS " +
                "(or at http://localhost on this computer), or scan a photo instead.", "error");
            return;
        }
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            say("This browser cannot use the camera. Scan a photo of the QR code instead.", "error");
            return;
        }
        say("Opening the camera…");
        navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" } }, audio: false })
            .then(function (media) {
                stream = media;
                video.srcObject = media;
                video.hidden = false;
                stopButton.hidden = false;
                startButton.hidden = true;
                return video.play();
            })
            .then(function () {
                say("Hold the passport QR code in front of the camera.");
                scanFrame();
            })
            .catch(function (error) {
                stop();
                say(cameraProblem(error), "error");
            });
    });
    stopButton.addEventListener("click", function () {
        stop();
        say("Scanning stopped.");
    });
    window.addEventListener("pagehide", stop);

    // --- Photo or image file (PNG, JPG, GIF, WebP, BMP or SVG) ---
    function decodeImage(image) {
        var width = image.naturalWidth || 600;   // an SVG without a size
        var height = image.naturalHeight || 600;
        // Large photos are tried smaller (faster, and jsQR copes better), small
        // images larger; inverted (light-on-dark) codes are tried as well.
        var longest = Math.max(width, height);
        var sizes = [1600, 1000, 600].map(function (target) {
            return Math.min(target / longest, longest < 300 ? 4 : 1);
        });
        for (var i = 0; i < sizes.length; i += 1) {
            var w = Math.max(1, Math.round(width * sizes[i]));
            var h = Math.max(1, Math.round(height * sizes[i]));
            var text = decode(image, w, h, "attemptBoth");
            if (text) {
                return text;
            }
        }
        return null;
    }

    fileInput.addEventListener("change", function () {
        var file = fileInput.files && fileInput.files[0];
        fileInput.value = "";
        if (!file) {
            return;
        }
        var isSvg = file.type === "image/svg+xml" || /\.svg$/i.test(file.name);
        if (!(file.type.indexOf("image/") === 0 || isSvg)) {
            say("That file is not an image. Choose a PNG, JPG or SVG picture of the QR code.", "error");
            return;
        }
        if (file.size > MAX_FILE_BYTES) {
            say("That image is larger than 15 MB. Choose a smaller photo.", "error");
            return;
        }
        say("Reading the QR code…");
        // A data: URL keeps the image within the page's Content Security Policy.
        var reader = new FileReader();
        reader.onerror = function () {
            say("That file could not be read. Choose another picture.", "error");
        };
        reader.onload = function () {
            var image = new Image();
            image.onload = function () {
                var text = null;
                try {
                    text = decodeImage(image);
                } catch (error) {
                    text = null;
                }
                if (!text) {
                    say("No QR code was found in that image. Use a sharp, well-lit picture " +
                        "in which the whole QR code is visible.", "error");
                    return;
                }
                found(text);
            };
            image.onerror = function () {
                say("That file could not be opened as an image (HEIC photos are not " +
                    "supported). Choose a PNG, JPG or SVG picture.", "error");
            };
            image.src = reader.result;
        };
        reader.readAsDataURL(file);
    });
}());

// Rejecting a batch needs a reason in the remarks (checked again on the server).
(function () {
    document.addEventListener("click", function (event) {
        var button = event.target.closest("button[data-require-remarks]");
        if (!button) return;
        var remarks = document.getElementById("remarks");
        if (remarks && !remarks.value.trim()) {
            event.preventDefault();
            event.stopImmediatePropagation();
            remarks.classList.add("is-invalid");
            remarks.setCustomValidity("Enter the reason for rejecting this batch.");
            remarks.reportValidity();
            remarks.addEventListener("input", function clear() {
                remarks.setCustomValidity("");
                remarks.classList.remove("is-invalid");
                remarks.removeEventListener("input", clear);
            });
            remarks.focus();
        }
    }, true);
})();

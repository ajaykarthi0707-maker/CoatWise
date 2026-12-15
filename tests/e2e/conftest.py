"""Browser (end-to-end) tests with Playwright, in the installed Google Chrome
and Microsoft Edge.

They are skipped unless COATWISE_E2E=1 is set, because they need a real
browser and take a minute or two:

    pip install -r requirements-e2e.txt
    $env:COATWISE_E2E = "1"; python -m pytest tests/e2e -v        (PowerShell)

A CoatWise server is started inside the test session on a free port, using
the test database (``coatwise_test_db``, never the live one) filled with the
demo data (modules/demo_data.py). The camera is Chrome's fake video device
playing a short video of a QR code.
"""
import os
import socket
import threading

import pytest

if os.environ.get("COATWISE_E2E") != "1":
    # Not requested: collect none of the browser tests (and import nothing below).
    collect_ignore_glob = ["test_*.py"]

try:
    from playwright import sync_api as playwright_api
except ImportError:  # pragma: no cover - only without the e2e requirements
    playwright_api = None
    collect_ignore_glob = ["test_*.py"]

import segno  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from app import create_app  # noqa: E402
from database import db  # noqa: E402
from modules import demo_data  # noqa: E402
from tests.conftest import TEST_DB_NAME  # noqa: E402

CHANNELS = ["chrome", "msedge"]
TABLES = ("login_attempts", "distributor_stock_movements", "dispatch_items", "dispatches",
          "order_status_history", "order_allocations", "order_items", "orders",
          "distributor_stock", "digital_product_passports", "quality_test_results", "quality_tests",
          "quality_parameters", "inventory_transactions", "finished_goods_inventory",
          "production_costs", "production_expenses", "production_events",
          "production_consumption", "production_batches", "formulation_items", "formulations",
          "products", "raw_materials", "activity_log", "users")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def live():
    """A running CoatWise with the demo data. Returns its base URL and the
    demo passports (valid and revoked)."""
    assert TEST_DB_NAME != "coatwise_db", "Refusing to use the live database."
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    settings = {"DB_NAME": TEST_DB_NAME, "APP_BASE_URL": base, "MAIL_SERVER": ""}

    seeder = create_app({**settings, "TESTING": True})  # CSRF is turned off on this one only
    with seeder.app_context():
        db.init_db()
        for table in TABLES:
            db.execute(f"DELETE FROM {table}")
        with seeder.test_request_context():
            demo_data.seed(demo_data.demo_client_factory(seeder), log=lambda _: None)
        rows = db.query_all("SELECT passport_code, verify_token, status, batch_code "
                            "FROM digital_product_passports ORDER BY id")

    app = create_app(settings)  # the browser uses a normal app, with CSRF checks on
    server = make_server("127.0.0.1", port, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {
        "base": base,
        "valid": next(r for r in rows if r["status"] == "ACTIVE"),
        "revoked": next(r for r in rows if r["status"] == "REVOKED"),
    }
    server.shutdown()


@pytest.fixture(scope="session")
def pw():
    with playwright_api.sync_playwright() as playwright:
        yield playwright


def qr_video(path, text, width=640, height=480, frames=10):
    """A short greyscale .y4m video of a QR code holding ``text`` (fake camera)."""
    rows = [list(r) for r in segno.make(text, error="m").matrix_iter(scale=1, border=4)]
    scale = min(width, height) * 3 // 4 // len(rows)
    size = len(rows) * scale
    left, top = (width - size) // 2, (height - size) // 2
    luma = bytearray([200] * (width * height))
    for y in range(size):
        row = rows[y // scale]
        start = (top + y) * width + left
        for x in range(size):
            luma[start + x] = 16 if row[x // scale] else 235
    chroma = bytes([128] * ((width // 2) * (height // 2)))
    with open(path, "wb") as fh:
        fh.write(f"YUV4MPEG2 W{width} H{height} F15:1 Ip A1:1 C420jpeg\n".encode())
        for _ in range(frames):
            fh.write(b"FRAME\n" + bytes(luma) + chroma + chroma)
    return path


def launch(pw, channel, video=None, allow_camera=True):
    """Start ``channel`` headless; with ``video`` its camera shows that file."""
    args = ["--use-fake-device-for-media-stream"]
    if video:
        args.append(f"--use-file-for-fake-video-capture={video}")
    args.append("--use-fake-ui-for-media-stream" if allow_camera else "--deny-permission-prompts")
    try:
        return pw.chromium.launch(channel=channel, headless=True, args=args)
    except playwright_api.Error as exc:
        pytest.skip(f"{channel} is not installed: {str(exc).splitlines()[0]}")


@pytest.fixture(params=CHANNELS)
def channel(request):
    return request.param


class Session:
    """A signed-in browser page that records console errors and CSP violations.

    Pages count as loaded at DOMContentLoaded: the page's own HTML and scripts
    are in, but the web fonts from Google Fonts may still be arriving (waiting
    for those made the tests fail whenever that network was slow).
    """

    def __init__(self, browser, live, role, camera=True):
        self.live = live
        self.context = browser.new_context(permissions=["camera"] if camera else [])
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("console", self._console)
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        if role:
            self.sign_in(role)

    def _console(self, message):
        url = (message.location or {}).get("url", "")
        if message.type == "error" and not url.endswith("/favicon.ico"):
            self.errors.append(f"{message.text} {url}")

    def sign_in(self, role):
        user = demo_data.DEMO_USERS[role]
        self.page.goto(self.live["base"] + "/login", wait_until="domcontentloaded")
        self.page.fill("#email", user["email"])
        self.page.fill("#password", demo_data.DEMO_PASSWORD)
        self.page.select_option("#role", role)
        self.page.click("button[type=submit]")
        self.page.wait_for_url("**/dashboard/**", wait_until="domcontentloaded")

    def goto(self, path):
        return self.page.goto(self.live["base"] + path, wait_until="domcontentloaded")

    def close(self):
        self.context.close()

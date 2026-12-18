"""A walk through CoatWise with the demo data, in Chrome and Edge: the
manufacturer's dashboard, paints, production, quality control and passports,
and the public QR page. Every page must render its demo records without
console or Content Security Policy errors. Run with COATWISE_E2E=1."""
import pytest

from tests.e2e.conftest import Session, launch

MANUFACTURER_PAGES = [
    ("/dashboard/manufacturer", ["Finished paint stock", "Batches in progress",
                                 "Low-stock materials", "Recent production batches"]),
    ("/manufacturer/products", ["Premium Interior Emulsion", "Synthetic Enamel Gloss",
                                "Waterproof Roof Coat", "Acrylic Distemper"]),
    ("/manufacturer/raw-materials", ["Titanium Dioxide (Rutile)", "Acrylic Binder",
                                     "In-can Preservative"]),
    ("/manufacturer/formulations", ["Premium Interior Emulsion - standard"]),
    ("/manufacturer/production", ["Completed", "In progress", "Planned", "Cancelled"]),
    ("/manufacturer/inventory", ["Inventory"]),
    ("/manufacturer/costs", ["Total production cost"]),
    ("/manufacturer/quality-control", ["Batches Tested", "Quality Pass Rate", "Recent tests"]),
    ("/manufacturer/quality-control/batches", ["Passed", "Failed", "In progress", "Pending"]),
    ("/manufacturer/quality-control/tests", ["Rohan Kulkarni (QC lab)"]),
    ("/manufacturer/quality-control/parameters", ["Viscosity", "pH Value (not applicable)",
                                                  "Synthetic Enamel Gloss"]),
    ("/manufacturer/passports", ["Passports issued", "Revoked", "Valid"]),
    ("/manufacturer/orders", ["Order Management", "Sahyadri Paint Dealers (Demo)",
                              "Pending", "Delivered", "Rejected"]),
    ("/manufacturer/dispatches", ["Dispatch Management", "In transit", "Delivered"]),
]


@pytest.fixture
def browser(pw, channel):
    instance = launch(pw, channel)
    yield instance
    instance.close()


def test_manufacturer_pages_show_the_demo_data(browser, live):
    session = Session(browser, live, "MANUFACTURER")
    for path, texts in MANUFACTURER_PAGES:
        response = session.goto(path)
        assert response.status == 200, path
        html = session.page.content()
        for text in texts:
            assert text in html, f"{path}: {text}"
    session.goto("/reports")  # the charts moved from the dashboard to Reports & Analytics
    assert session.page.locator("canvas").count() >= 4  # production, stock and order charts
    assert session.errors == [], session.errors
    session.close()


def test_passport_page_and_qr_code(browser, live):
    session = Session(browser, live, "MANUFACTURER")
    session.goto(f"/manufacturer/passports/{live['valid']['passport_code']}")
    qr = session.page.locator("img.cw-qr")
    qr.wait_for()
    assert session.page.evaluate("document.querySelector('img.cw-qr').naturalWidth") > 0
    assert "Genuine and valid" in session.page.content()
    session.goto(f"/manufacturer/passports/{live['revoked']['passport_code']}")
    assert "Revoked: not valid" in session.page.content()
    assert session.errors == []
    session.close()


def test_public_qr_page_needs_no_sign_in(browser, live):
    visitor = Session(browser, live, None)
    response = visitor.goto(f"/verify/{live['valid']['verify_token']}")
    assert response.status == 200
    html = visitor.page.content()
    for text in ("Genuine and valid", "Indradhanush Coatings", live["valid"]["batch_code"],
                 "Quality approved"):
        assert text in html, text
    assert visitor.goto("/verify/" + "0" * 32).status == 404
    assert "No passport found" in visitor.page.content()
    visitor.close()


@pytest.mark.parametrize("role", ["DISTRIBUTOR", "DEALER"])
def test_distributors_and_dealers_browse_active_passports(browser, live, role):
    session = Session(browser, live, role)
    session.goto(f"/{role.lower()}/paint-passport")
    html = session.page.content()
    assert live["valid"]["passport_code"] in html
    assert live["revoked"]["passport_code"] not in html  # only active passports are listed
    session.page.click(f"text={live['valid']['passport_code']}")
    session.page.wait_for_url(f"**/passports/{live['valid']['passport_code']}")
    assert "Read-only" in session.page.content()
    assert session.errors == []
    session.close()


# --- Phase 6: orders in the browser ---------------------------------------------------------
ROLE_ORDER_PAGES = {
    "DISTRIBUTOR": [
        ("/distributor/orders", ["Orders from customers", "Shree Colour House (Demo)"]),
        ("/distributor/orders?view=purchases", ["My orders to manufacturers", "Dispatched"]),
        ("/distributor/inventory", ["Stock on hand", "Committed", "Free stock",
                                    "Received from manufacturer"]),
        ("/distributor/deliveries", ["On the way to you", "Your dispatches to customers"]),
    ],
    "DEALER": [
        ("/dealer/products", ["Premium Interior Emulsion", "Exterior Weathercoat Emulsion"]),
        ("/dealer/order-history", ["My Orders", "Delivered", "Cancelled"]),
    ],
}


@pytest.mark.parametrize("role", list(ROLE_ORDER_PAGES))
def test_order_pages_show_the_demo_orders(browser, live, role):
    session = Session(browser, live, role)
    for path, texts in ROLE_ORDER_PAGES[role]:
        response = session.goto(path)
        assert response.status == 200, path
        html = session.page.content()
        for text in texts:
            assert text in html, f"{path}: {text}"
    assert session.errors == [], session.errors
    session.close()


def _confirm(page):
    """Accept CoatWise's on-page confirmation dialog (it replaced the browser's confirm())."""
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator(".cw-confirm.show .cw-confirm-yes").click()


def test_dealer_orders_and_distributor_dispatches_in_the_browser(browser, live):
    # Role codes: DEALER is the customer, DISTRIBUTOR is the dealer (shown names since the rename).
    dealer = Session(browser, live, "DEALER")
    dealer.goto("/dealer/products")
    dealer.page.locator("table a:has-text('Premium Interior Emulsion')").first.click()
    dealer.page.locator("table a:has-text('Order')").first.click()
    dealer.page.wait_for_url("**/dealer/place-order?supplier_id=*", wait_until="domcontentloaded")
    quantity = dealer.page.locator("input[data-order-qty]").first
    quantity.fill("1")
    assert "₹" in dealer.page.locator("[data-order-total]").inner_text()  # live total
    dealer.page.click("form[data-order-form] button[type=submit]")
    _confirm(dealer.page)
    dealer.page.wait_for_url("**/orders/ORD-*", wait_until="domcontentloaded")
    number = dealer.page.url.rsplit("/", 1)[1]
    assert "Order created" in dealer.page.content()
    assert dealer.errors == [], dealer.errors
    dealer.close()

    distributor = Session(browser, live, "DISTRIBUTOR")
    distributor.goto(f"/orders/{number}")
    distributor.page.click("form[action$='/accept'] button")
    _confirm(distributor.page)
    assert "Its stock is now reserved" in distributor.page.content()
    with distributor.page.expect_navigation(wait_until="domcontentloaded"):
        distributor.page.click("button:has-text('Start processing')")
    distributor.page.fill("#transporter_name", "Gati Express")
    distributor.page.click("form[action*='/dispatch'] button[type=submit]")
    _confirm(distributor.page)
    html = distributor.page.content()
    assert "Dispatch DSP-" in html and "Gati Express" in html
    assert distributor.errors == [], distributor.errors
    distributor.close()

    dealer = Session(browser, live, "DEALER")
    dealer.goto(f"/orders/{number}")
    dealer.page.click("form[action$='/confirm-delivery'] button")
    _confirm(dealer.page)
    assert "Delivery of order" in dealer.page.content()
    steps = dealer.page.locator(".cw-track-step")
    assert steps.count() > 0 and dealer.page.locator(".cw-track-done").count() == steps.count()
    assert dealer.errors == [], dealer.errors
    dealer.close()

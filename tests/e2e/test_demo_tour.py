"""A walk through CoatWise with the demo data, in Chrome and Edge: the
manufacturer's dashboard, paints, production, quality control and passports,
and the public QR page. Every page must render its demo records without
console or Content Security Policy errors. Run with COATWISE_E2E=1."""
import pytest

from tests.e2e.conftest import Session, launch

MANUFACTURER_PAGES = [
    ("/dashboard/manufacturer", ["Total Production Batches", "Completed Batches",
                                 "Low Stock Materials", "Recent production batches"]),
    ("/manufacturer/products", ["Premium Interior Emulsion", "Synthetic Enamel Gloss",
                                "Waterproof Roof Coat", "Acrylic Distemper"]),
    ("/manufacturer/raw-materials", ["Titanium Dioxide (Rutile)", "Acrylic Binder",
                                     "In-can Preservative"]),
    ("/manufacturer/formulations", ["Premium Interior Emulsion - standard"]),
    ("/manufacturer/production", ["Completed", "In progress", "Planned", "Draft", "Cancelled"]),
    ("/manufacturer/inventory", ["Inventory"]),
    ("/manufacturer/costs", ["Total production cost"]),
    ("/manufacturer/quality-control", ["Batches Tested", "Quality Pass Rate", "Recent tests"]),
    ("/manufacturer/quality-control/batches", ["Passed", "Failed", "In progress", "Pending"]),
    ("/manufacturer/quality-control/tests", ["Rohan Kulkarni (QC lab)"]),
    ("/manufacturer/quality-control/parameters", ["Viscosity", "pH Value (not applicable)",
                                                  "Synthetic Enamel Gloss"]),
    ("/manufacturer/passports", ["Passports issued", "Revoked", "Valid"]),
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
    session.goto("/dashboard/manufacturer")
    assert session.page.locator("canvas").count() >= 4  # production, cost and stock charts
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
                 "Viscosity", "Within limits"):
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

"""QR scanning on the distributor and dealer Digital Paint Passport pages, in
Chrome and Edge: camera, picture uploads (SVG, PNG, JPG, a photo of a whole
page), invalid pictures, valid and revoked passports, manual look-up and
permissions. Run with COATWISE_E2E=1 (see conftest.py)."""
import pytest
import segno

from tests.e2e.conftest import CHANNELS, Session, launch, qr_video

PAGES = {"DISTRIBUTOR": "/distributor/paint-passport", "DEALER": "/dealer/paint-passport"}
ROLES = list(PAGES)


@pytest.fixture(scope="session")
def qr_files(pw, live, tmp_path_factory):
    """Passport QR pictures as a manufacturer would print them and a dealer
    would photograph them, plus pictures that must be refused."""
    folder = tmp_path_factory.mktemp("qr")
    browser = None
    for name in CHANNELS:
        try:
            browser = pw.chromium.launch(channel=name, headless=True)
            break
        except Exception:  # noqa: BLE001 - try the next installed browser
            continue
    if browser is None:
        pytest.skip("Neither Chrome nor Edge is installed.")
    maker = Session(browser, live, "MANUFACTURER")
    files = {}
    for kind in ("valid", "revoked"):
        code = live[kind]["passport_code"]
        response = maker.page.request.get(f"{live['base']}/manufacturer/passports/{code}/qr.svg")
        assert response.ok
        files[f"{kind}.svg"] = folder / f"{kind}.svg"
        files[f"{kind}.svg"].write_bytes(response.body())
    maker.goto(f"/manufacturer/passports/{live['valid']['passport_code']}")
    qr = maker.page.locator("img.cw-qr")
    files["valid.png"] = folder / "valid.png"
    qr.screenshot(path=files["valid.png"], type="png")
    files["valid.jpg"] = folder / "valid.jpg"
    qr.screenshot(path=files["valid.jpg"], type="jpeg", quality=70)
    maker.page.set_viewport_size({"width": 1600, "height": 1200})
    files["page-photo.jpg"] = folder / "page-photo.jpg"  # the QR among other content
    maker.page.screenshot(path=files["page-photo.jpg"], type="jpeg", quality=80, full_page=True)
    maker.goto("/manufacturer/quality-control")
    files["no-qr.png"] = folder / "no-qr.png"
    maker.page.screenshot(path=files["no-qr.png"])
    maker.close()
    browser.close()

    files["other-qr.png"] = folder / "other-qr.png"
    segno.make("https://example.com/not-a-passport").save(str(files["other-qr.png"]), scale=8)
    files["unknown-token.png"] = folder / "unknown-token.png"
    segno.make(f"{live['base']}/verify/{'0' * 32}").save(str(files["unknown-token.png"]), scale=8)
    files["broken.png"] = folder / "broken.png"
    files["broken.png"].write_bytes(b"this is not really an image")
    files["notes.txt"] = folder / "notes.txt"
    files["notes.txt"].write_text("not an image")
    return files


@pytest.fixture(scope="module")
def camera_videos(live, tmp_path_factory):
    folder = tmp_path_factory.mktemp("camera")
    return {kind: str(qr_video(folder / f"{kind}.y4m",
                               f"{live['base']}/verify/{live[kind]['verify_token']}"))
            for kind in ("valid", "revoked")}


@pytest.fixture
def browser(pw, channel, camera_videos):
    """``channel`` with a camera that shows the valid passport's QR code."""
    instance = launch(pw, channel, camera_videos["valid"])
    yield instance
    instance.close()


def status(session):
    return session.page.locator("[data-scan-status]")


def upload(session, path):
    session.page.set_input_files("[data-scan-file]", str(path))


def expect_passport(session, passport, text):
    session.page.wait_for_url(f"**/passports/{passport['passport_code']}", timeout=20000)
    assert text in session.page.content()


@pytest.mark.parametrize("role", ROLES)
def test_scanner_is_ready(browser, live, role):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    assert session.page.evaluate("typeof window.jsQR") == "function"  # loaded under the CSP
    assert session.page.locator("[data-scan-start]").is_enabled()
    assert session.page.locator("[data-scan-file]").is_enabled()
    assert session.errors == []
    session.close()


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("picture", ["valid.svg", "valid.png", "valid.jpg", "page-photo.jpg"])
def test_uploading_a_valid_passport_qr(browser, live, qr_files, role, picture):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    upload(session, qr_files[picture])
    expect_passport(session, live["valid"], "Genuine and valid")
    html = session.page.content()
    assert live["valid"]["batch_code"] in html and "Quality test results" in html
    for secret in ("₹", "Titanium", "Supplier", live["valid"]["verify_token"]):
        assert secret not in html, secret  # nothing confidential is shown
    assert session.errors == []
    session.close()


@pytest.mark.parametrize("role", ROLES)
def test_uploading_a_revoked_passport_qr(browser, live, qr_files, role):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    upload(session, qr_files["revoked.svg"])
    expect_passport(session, live["revoked"], "Revoked: not valid")
    session.close()


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("picture, message", [
    ("no-qr.png", "No QR code was found"),
    ("other-qr.png", "not a CoatWise product passport"),
    ("broken.png", "could not be opened as an image"),
    ("notes.txt", "not an image"),
])
def test_invalid_pictures_are_explained(browser, live, qr_files, role, picture, message):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    upload(session, qr_files[picture])
    status(session).filter(has_text=message).wait_for(timeout=20000)
    assert session.page.url.endswith(PAGES[role])  # stays on the page
    assert session.errors == []
    session.close()


@pytest.mark.parametrize("role", ROLES)
def test_a_qr_with_an_unknown_token_is_not_genuine(browser, live, qr_files, role):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    upload(session, qr_files["unknown-token.png"])
    session.page.get_by_text("may not be genuine").wait_for(timeout=20000)
    session.close()


@pytest.mark.parametrize("role", ROLES)
def test_camera_scan_of_a_valid_passport(browser, live, role):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    session.page.click("[data-scan-start]")
    expect_passport(session, live["valid"], "Genuine and valid")
    assert session.errors == []
    session.close()


def test_camera_scan_of_a_revoked_passport(pw, channel, camera_videos, live):
    browser = launch(pw, channel, camera_videos["revoked"])
    session = Session(browser, live, "DEALER")
    session.goto(PAGES["DEALER"])
    session.page.click("[data-scan-start]")
    expect_passport(session, live["revoked"], "Revoked: not valid")
    browser.close()


def test_refused_camera_is_explained_and_upload_still_works(pw, channel, qr_files, live):
    browser = launch(pw, channel, allow_camera=False)
    session = Session(browser, live, "DISTRIBUTOR", camera=False)
    session.goto(PAGES["DISTRIBUTOR"])
    session.page.click("[data-scan-start]")
    status(session).filter(has_text="Camera access was blocked").wait_for(timeout=20000)
    upload(session, qr_files["valid.png"])
    expect_passport(session, live["valid"], "Genuine and valid")
    browser.close()


@pytest.mark.parametrize("role", ROLES)
def test_manual_passport_id_lookup(browser, live, role):
    session = Session(browser, live, role)
    session.goto(PAGES[role])
    session.page.fill("#code", live["valid"]["passport_code"].lower())
    session.page.click("[data-lookup-form] button[type=submit]")
    expect_passport(session, live["valid"], "Genuine and valid")
    session.goto(PAGES[role])
    session.page.fill("#code", "DPP-999-99999")
    session.page.click("[data-lookup-form] button[type=submit]")
    session.page.get_by_text("may not be genuine").wait_for()
    session.close()


def test_each_role_sees_only_its_own_passport_page(browser, live):
    for role, own in PAGES.items():
        session = Session(browser, live, role)
        other = next(p for r, p in PAGES.items() if r != role)
        assert session.goto(own).status == 200
        assert session.goto(other).status == 403
        assert session.goto("/manufacturer/quality-control").status == 403
        assert session.goto("/manufacturer/passports").status == 403
        session.close()
    maker = Session(browser, live, "MANUFACTURER")
    assert maker.goto(PAGES["DEALER"]).status == 403
    maker.close()

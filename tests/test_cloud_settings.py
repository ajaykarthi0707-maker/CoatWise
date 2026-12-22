"""Settings for a cloud host whose disk is wiped on restart (such as Render's free plan):
uploaded files kept in the database, a Business Data Reset that needs a downloaded
backup, and a reset where the database user is not allowed to ALTER tables.
Run with:  python -m pytest -v tests/test_cloud_settings.py"""
import io
import os
import re

import pymysql

from database import db
from modules import data_reset, file_store
from tests.test_customer_roles import delivered_customer_order, priced_stock
from tests.test_data_reset import admin, backups, counts, execute, seeded  # noqa: F401
from tests.test_engagement import raise_ticket
from tests.test_phase3 import maker  # noqa: F401  (fixture)
from tests.test_phase6 import dealer, distributor  # noqa: F401  (fixtures)

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4  # every byte value, as a real photo has


def stored(app):
    with app.app_context():
        return db.query_all("SELECT folder, name, content FROM stored_files ORDER BY folder")


def business(app):
    with app.app_context():
        return data_reset.table_counts(data_reset.business_tables())


def uploads(app, folder):
    path = os.path.join(app.root_path, "uploads", folder)
    return set(os.listdir(path)) if os.path.isdir(path) else set()


# --- Uploaded files in the database ---------------------------------------------------------
def test_file_store_keeps_files_in_the_database(app):
    app.config["FILE_STORAGE"] = "database"
    with app.test_request_context():
        file_store.save("support", "abc.png", PNG)
        response = file_store.send("support", "../abc.png", max_age=0)  # path parts ignored
        response.direct_passthrough = False
        assert response.get_data() == PNG and response.mimetype == "image/png"
        file_store.save("returns", "abc.webp", b"RIFF")
        assert file_store.send("returns", "abc.webp").mimetype == "image/webp"
        try:
            file_store.send("support", "missing.png")
            raise AssertionError("a missing file must be a 404")
        except Exception as exc:  # noqa: BLE001
            assert getattr(exc, "code", None) == 404
    assert "abc.png" not in uploads(app, "support")  # nothing written to the server's disk
    assert [r["folder"] for r in stored(app)] == ["returns", "support"]


def test_support_attachment_and_return_photo_survive_without_the_disk(
        app, actions, client, maker, distributor, dealer):
    app.config["FILE_STORAGE"] = "database"
    dist, dist_user = distributor
    customer, _ = dealer

    number = raise_ticket(customer, attachment=(io.BytesIO(PNG), "photo.png"))
    assert customer.get(f"/support/{number}/attachment").data == PNG

    product, _ = priced_stock(app, client, maker, dist)
    order = delivered_customer_order(app, dist, customer, dist_user, product, 2)
    with app.app_context():
        item = db.query_one("SELECT id FROM order_items WHERE order_id = %s",
                            (order["id"],))["id"]
    response = customer.post("/returns/new", data={
        "item_id": item, "request_type": "RETURN", "quantity": "1", "reason": "Wrong shade",
        "image": (io.BytesIO(PNG), "photo.png")}, content_type="multipart/form-data")
    assert response.status_code == 302
    ret = re.search(r"/returns/(RET-\d+)", response.headers["Location"])[1]
    assert customer.get(f"/returns/{ret}/image").get_data() == PNG
    assert dist.get(f"/returns/{ret}/image").get_data() == PNG

    rows = stored(app)
    assert sorted(r["folder"] for r in rows) == ["returns", "support"]
    assert all(r["content"] == PNG for r in rows)
    # Neither file was written to the server's disk.
    assert not any(r["name"] in uploads(app, r["folder"]) for r in rows)


def test_stored_files_are_in_the_backup_and_restored_byte_for_byte(app, admin, backups):
    app.config["FILE_STORAGE"] = "database"
    with app.test_request_context():
        file_store.save("returns", "big.png", PNG * 700)  # about 0.9 MB, the largest allowed
    response = admin.post("/admin/reset-data/backup")
    assert response.status_code == 302
    path = str(backups / os.listdir(backups)[0])
    assert execute(admin).status_code == 200
    assert not stored(app)  # cleared with the rest of the business data
    with app.app_context():
        data_reset.restore_backup(path)
    assert [r["content"] for r in stored(app)] == [PNG * 700]


# --- Reset that requires a downloaded backup ------------------------------------------------
def test_without_the_setting_the_reset_works_as_before(app, admin, seeded):
    assert not app.config["RESET_REQUIRE_BACKUP_DOWNLOAD"]
    assert "skip-backup" in admin.get("/admin/reset-data").get_data(as_text=True)
    admin.post("/admin/reset-data/skip-backup")
    assert execute(admin).status_code == 200
    assert not any(business(app).values())


def test_the_reset_needs_a_downloaded_backup(app, admin, seeded, backups):
    app.config["RESET_REQUIRE_BACKUP_DOWNLOAD"] = True
    before = counts(app)

    # No reset without a backup: the option is hidden and refused if posted anyway.
    page = admin.get("/admin/reset-data").get_data(as_text=True)
    assert "skip-backup" not in page
    response = admin.post("/admin/reset-data/skip-backup", follow_redirects=True)
    assert "needs a backup that you have downloaded" in response.get_data(as_text=True)
    with admin.session_transaction() as sess:
        assert "data_reset" not in sess

    # A backup that was made but not downloaded is not enough.
    assert admin.post("/admin/reset-data/backup").status_code == 302
    filename = os.listdir(backups)[0]
    page = admin.get("/admin/reset-data/confirm").get_data(as_text=True)
    assert "Download the backup" in page
    response = execute(admin)
    assert response.status_code == 302 and response.location.endswith("/admin/reset-data/confirm")
    assert counts(app) == before

    # Another file name does not count as this reset's download.
    assert admin.get("/admin/reset-data/backups/coatwise-backup-20200101-000000.sql"
                     ).status_code == 404
    assert execute(admin).status_code == 302 and counts(app) == before

    download = admin.get(f"/admin/reset-data/backups/{filename}")
    assert download.status_code == 200 and download.data.rstrip().endswith(
        data_reset.END_MARKER.encode())
    assert "Backup downloaded" in admin.get("/admin/reset-data/confirm").get_data(as_text=True)
    assert execute(admin).status_code == 200
    assert not any(business(app).values())


# --- A database user without ALTER (the cloud app user) -------------------------------------
def test_reset_succeeds_when_the_numbering_cannot_be_restarted(app, admin, seeded, monkeypatch):
    real = data_reset.execute
    refused = []

    def no_alter(sql, params=()):
        if sql.startswith("ALTER TABLE"):
            refused.append(sql)
            raise pymysql.err.OperationalError(1142, "ALTER command denied to user")
        return real(sql, params)

    monkeypatch.setattr(data_reset, "execute", no_alter)
    admin.post("/admin/reset-data/skip-backup")
    response = execute(admin)
    html = response.get_data(as_text=True)
    assert response.status_code == 200 and refused
    assert "Business data reset complete" in html and "rolled back" not in html
    assert not any(business(app).values())
    with app.app_context():
        assert db.query_one("SELECT id FROM activity_log WHERE action = 'DATA_RESET'")


# --- Startup safety on a cloud host ---------------------------------------------------------
DB_SETTINGS = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
CLOUD_SIGNALS = ({"RENDER": "true"}, {"PROXY_FIX_HOPS": "1"}, {"DB_SSL": "true"},
                 {"FILE_STORAGE": "database"})


def start(monkeypatch, env, config=None):
    """create_app() with exactly these environment settings (no .env values), no
    database connection is made at startup."""
    import importlib

    import config as config_module
    from app import create_app

    for key in DB_SETTINGS + ("RENDER", "PROXY_FIX_HOPS", "DB_SSL", "FILE_STORAGE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)  # ignore local .env files
    importlib.reload(config_module)
    import app as app_module
    monkeypatch.setattr(app_module, "Config", config_module.Config)
    try:
        return create_app({"SECRET_KEY": "x", **(config or {})})
    finally:
        monkeypatch.undo()
        importlib.reload(config_module)


def test_cloud_signals_require_every_database_setting(monkeypatch):
    for signal in CLOUD_SIGNALS:
        try:
            start(monkeypatch, {**signal, "DB_HOST": "db.example.com"})
            raise AssertionError(f"started without database settings: {signal}")
        except RuntimeError as exc:
            message = str(exc)
            assert "DB_USER, DB_PASSWORD, DB_NAME not set" in message, (signal, message)
            assert "db.example.com" not in message  # names only, never values


def test_cloud_starts_when_every_database_setting_is_given(monkeypatch):
    env = {"RENDER": "true", "DB_HOST": "db.example.com", "DB_USER": "app",
           "DB_PASSWORD": "pw", "DB_NAME": "coatwise_demo"}
    assert start(monkeypatch, env).config["DB_HOST"] == "db.example.com"


def test_without_cloud_signals_local_defaults_still_work(monkeypatch):
    app = start(monkeypatch, {"RENDER": "false"})
    assert (app.config["DB_HOST"], app.config["DB_NAME"]) == ("127.0.0.1", "coatwise_db")

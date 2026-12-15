"""The application explains a database outage instead of crashing.

These tests point the app at a wrong password and at a port where no MySQL
server listens; they need no test database.
Run with:  python -m pytest -v tests/test_database_errors.py"""
import pytest

from app import create_app


@pytest.mark.parametrize("override, expected", [
    ({"DB_PASSWORD": "definitely-not-the-password"}, "password in the .env file does not match"),
    ({"DB_PORT": 3399}, "Check that the MySQL84 service is running"),
])
def test_database_outage_shows_a_clear_message(override, expected):
    app = create_app({"TESTING": True, "SECRET_KEY": "x", "WTF_CSRF_ENABLED": False,
                      "DB_NAME": "coatwise_test_db", **override})
    client = app.test_client()

    page = client.post("/login", data={"email": "a@example.com", "password": "x", "role": "ADMIN"})
    html = page.get_data(as_text=True)
    assert page.status_code == 503
    assert "Database unavailable" in html and expected in html
    assert "Traceback" not in html and "OperationalError" not in html


def test_env_file_values_win_over_inherited_environment(monkeypatch):
    """A changed .env takes effect even if the process already had old values."""
    import importlib

    import config

    monkeypatch.setenv("DB_PASSWORD", "stale-value-from-an-earlier-start")
    importlib.reload(config)
    try:
        assert config.Config.DB_PASSWORD != "stale-value-from-an-earlier-start"
    finally:
        monkeypatch.undo()
        importlib.reload(config)

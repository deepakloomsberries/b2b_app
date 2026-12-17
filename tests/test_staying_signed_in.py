"""A device stays signed in: across app restarts, for the number of days chosen in Settings."""
import importlib
import os
import stat
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from werkzeug.security import generate_password_hash

from conftest import login, post_with_csrf

PASSWORD = "Passw0rd123!"
DAY = 86400


def _add_user(db, name="sales1"):
    with db() as conn:
        conn.execute(
            "INSERT INTO users (name, email, role, password, created_at) VALUES (?, ?, 'user', ?, 'x')",
            (name, f"{name}@example.com", generate_password_hash(PASSWORD)),
        )
        conn.commit()
        return conn.execute("SELECT id FROM users WHERE name = ?", (name,)).fetchone()[0]


def _cookie_days(response):
    """Days until the login cookie in this response expires (None if it is not kept)."""
    for header in response.headers.getlist("Set-Cookie"):
        if header.startswith("session="):
            parts = dict(
                part.strip().split("=", 1) for part in header.split(";")[1:] if "=" in part
            )
            if "Expires" not in parts:
                return None
            expires = parsedate_to_datetime(parts["Expires"])
            return (expires - datetime.now(timezone.utc)).total_seconds() / DAY
    raise AssertionError("no login cookie in the response")


def _set_login_days(app_module, days):
    admin = app_module.app.test_client()
    login(admin)
    post_with_csrf(
        admin, "/admin",
        {"action": "save_settings", "settings_keys": "login_days", "login_days": str(days)},
        get_path="/admin",
    )


def _jump(monkeypatch, start, days):
    monkeypatch.setattr(time, "time", lambda: start + days * DAY)


def test_login_cookie_is_kept_for_30_days_by_default(client):
    login(client)
    days = _cookie_days(client.get("/customers"))
    assert 29.9 < days <= 30


def test_login_cookie_follows_the_setting(app_module, db):
    _add_user(db)
    _set_login_days(app_module, 15)
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    assert 14.9 < _cookie_days(client.get("/customers")) <= 15
    # A device that was already signed in picks up a new choice on its next visit.
    _set_login_days(app_module, 90)
    assert 89.9 < _cookie_days(client.get("/customers")) <= 90


def test_setting_only_accepts_the_listed_choices(app_module, db):
    _set_login_days(app_module, 15)
    _set_login_days(app_module, 4000)
    with app_module.app.test_request_context():
        assert app_module.login_days() in (15, 30)  # the odd value was not taken
        assert app_module.login_days() <= app_module.MAX_LOGIN_DAYS


def test_sign_in_page_goes_straight_to_home_when_already_signed_in(client):
    login(client)
    response = client.get("/login")
    assert response.status_code == 302 and response.headers["Location"] == "/"
    assert client.get("/").status_code == 200


def test_sign_in_page_still_shows_for_someone_signed_out(app_module, db):
    user_id = _add_user(db)
    client = app_module.app.test_client()
    assert b'name="password"' in client.get("/login").data
    login(client, "sales1", PASSWORD)
    with db() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    response = client.get("/login")  # a deleted user must not loop between pages
    assert response.status_code == 200 and b'name="password"' in response.data


def test_someone_else_can_still_sign_in_from_the_login_form(app_module, db):
    _add_user(db)
    client = app_module.app.test_client()
    login(client)  # admin
    with client.session_transaction() as state:
        token = state["_csrf_token"]
    client.post("/login", data={"csrf_token": token, "username": "sales1", "password": PASSWORD})
    assert client.get("/admin").status_code == 302  # now the salesman, not the admin


def test_unused_device_is_signed_out_after_the_chosen_days(app_module, db, monkeypatch):
    _add_user(db)
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    start = time.time()
    _jump(monkeypatch, start, 29)
    assert client.get("/customers").status_code == 200
    _jump(monkeypatch, start, 29 + 31)  # 31 days since that last visit
    response = client.get("/customers")
    assert response.status_code == 302 and response.headers["Location"].endswith("/login")
    assert b'name="password"' in client.get("/login").data


def test_every_visit_restarts_the_countdown(app_module, db, monkeypatch):
    _add_user(db)
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    start = time.time()
    for day in (20, 40, 60, 80, 100):  # never more than 20 days apart
        _jump(monkeypatch, start, day)
        assert client.get("/customers").status_code == 200, day


def test_shorter_setting_applies_to_devices_already_signed_in(app_module, db, monkeypatch):
    _add_user(db)
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    start = time.time()
    _set_login_days(app_module, 7)
    _jump(monkeypatch, start, 8)
    assert client.get("/customers").status_code == 302


def test_longer_setting_keeps_a_device_signed_in(app_module, db, monkeypatch):
    _add_user(db)
    _set_login_days(app_module, 90)
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    start = time.time()
    _jump(monkeypatch, start, 60)
    assert client.get("/customers").status_code == 200


# ---- the key that signs login cookies ------------------------------------------

def test_login_key_is_created_once_and_reused(app_module, tmp_path):
    path = tmp_path / ".secret_key"
    first = app_module.stored_secret_key(str(path))
    assert len(first) == 64 and path.read_text() == first
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600  # private to the app's user
    assert app_module.stored_secret_key(str(path)) == first
    assert [item.name for item in tmp_path.iterdir() if item.name.endswith(".tmp")] == []


def test_damaged_login_key_file_is_replaced(app_module, tmp_path):
    path = tmp_path / ".secret_key"
    path.write_text("")
    key = app_module.stored_secret_key(str(path))
    assert len(key) == 64 and path.read_text() == key


def test_unwritable_folder_still_starts_the_app(app_module, tmp_path):
    key = app_module.stored_secret_key(str(tmp_path / "missing-folder" / ".secret_key"))
    assert len(key) == 64


def test_sign_in_survives_a_restart_without_a_key_in_env(tmp_path, monkeypatch):
    """Two starts of the app ("before and after an update") share one key,
    so a cookie from before the restart still signs the user in after it."""
    db_path = tmp_path / "live.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("FLASK_SECRET_KEY", "")  # stays empty even if a .env file is read
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "Adminpass123!")
    monkeypatch.setenv("AUTO_BACKUP", "off")
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON", raising=False)

    import app as appmod

    def start():
        importlib.reload(appmod)
        appmod.init_db()
        appmod._seed_default_admin()
        appmod._db_initialized = True
        return appmod.app

    before = start()
    key = before.secret_key
    assert (tmp_path / ".secret_key").read_text() == key
    client = before.test_client()
    login(client)
    cookie = client.get_cookie("session").value

    after = start()
    assert after.secret_key == key
    fresh = after.test_client()
    fresh.set_cookie("session", cookie)
    assert fresh.get("/customers").status_code == 200

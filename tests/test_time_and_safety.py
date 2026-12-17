"""Local time, data safety, sessions and backups."""
import sqlite3
from datetime import datetime, timezone

from werkzeug.security import generate_password_hash

from conftest import extract_csrf, login, post_with_csrf


def _customer(db, name="Cust"):
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, address, created_at) VALUES (?, '1', 'a', '2026-01-01T00:00:00')",
            (name,),
        )
        conn.commit()
        return conn.execute("SELECT id FROM customers WHERE name = ?", (name,)).fetchone()[0]


def _order(db, customer_id, number, created_at, submitted_by="admin"):
    with db() as conn:
        conn.execute(
            "INSERT INTO orders (order_number, customer_id, created_at, submitted_by) VALUES (?, ?, ?, ?)",
            (number, customer_id, created_at, submitted_by),
        )
        conn.commit()


def _freeze(monkeypatch, app_module, utc_moment):
    """Pin 'now' (given in UTC) for everything that asks the business clock."""
    moment = datetime.fromisoformat(utc_moment).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(app_module.timeutil, "local_now", lambda tz: moment.astimezone(tz))


# ---- local time -------------------------------------------------------------

def test_times_are_shown_in_saudi_time_by_default(client, db):
    login(client)
    customer_id = _customer(db)
    _order(db, customer_id, "ORD-LATE", "2026-12-03T22:30:00")
    data = client.get("/orders/ORD-LATE/items").get_json()
    assert data["created_label"] == "04 Dec 2026, 01:30 AM"


def test_time_zone_setting_changes_displayed_time(client, db):
    login(client)
    customer_id = _customer(db)
    _order(db, customer_id, "ORD-LATE", "2026-12-03T22:30:00")
    post_with_csrf(
        client, "/admin",
        {"action": "save_settings", "settings_keys": "timezone", "timezone": "Asia/Kolkata"},
        get_path="/admin",
    )
    data = client.get("/orders/ORD-LATE/items").get_json()
    assert data["created_label"] == "04 Dec 2026, 04:00 AM"


def test_date_filter_uses_local_days(client, db):
    login(client)
    customer_id = _customer(db)
    _order(db, customer_id, "ORD-IN", "2026-12-03T22:30:00")   # 4 Dec 01:30 in Riyadh
    _order(db, customer_id, "ORD-OUT", "2026-12-04T21:30:00")  # 5 Dec 00:30 in Riyadh
    html = client.get("/orders-mobile?start_date=2026-12-04&end_date=2026-12-04").data.decode()
    assert "ORD-IN" in html
    assert "ORD-OUT" not in html
    html = client.get("/orders?view=history&start_date=2026-12-05").data.decode()
    assert "ORD-OUT" in html and "ORD-IN" not in html


def test_today_and_order_number_follow_the_local_day(client, db, app_module, monkeypatch):
    login(client)
    customer_id = _customer(db)
    # 22:30 UTC on the 3rd is already the 4th in Saudi Arabia.
    _freeze(monkeypatch, app_module, "2026-12-03T22:30:00")
    _order(db, customer_id, "ORD-TODAY", "2026-12-03T21:45:00")
    _order(db, customer_id, "ORD-YESTERDAY", "2026-12-03T20:00:00")
    html = client.get("/dashboard-mobile").data.decode()
    assert "start_date=2026-12-04" in html
    today_card = html[html.find("Orders today"):html.find("Open orders")]
    assert '<div class="stat-value">1</div>' in today_card
    with app_module.app.test_request_context("/"):
        with db() as conn:
            assert app_module.generate_order_number(conn).startswith("ORD-20261204-")


def test_notification_expiry_is_entered_in_local_time(client, db):
    login(client)
    post_with_csrf(
        client, "/admin",
        {"action": "create_notification", "notification_title": "Hi", "notification_message": "There",
         "notification_role": "all", "notification_priority": "info",
         "notification_expires_at": "2026-12-05T18:00"},
        get_path="/admin",
    )
    with db() as conn:
        stored = conn.execute("SELECT expires_at FROM notifications WHERE title = 'Hi'").fetchone()[0]
    assert stored == "2026-12-05T15:00:00"  # 18:00 Riyadh


def test_notification_feed_times_are_marked_utc(client, db):
    login(client)
    with db() as conn:
        conn.execute(
            "INSERT INTO notifications (title, message, audience_role, priority, created_at) "
            "VALUES ('T', 'M', 'all', 'info', '2026-12-03T09:00:00.123456')"
        )
        conn.commit()
    feed = client.get("/notifications").get_json()["notifications"]
    assert feed[0]["created_at"] == "2026-12-03T09:00:00Z"


# ---- data safety --------------------------------------------------------------

def test_buyer_with_orders_cannot_be_deleted(client, db):
    login(client)
    customer_id = _customer(db, "Has Orders")
    _order(db, customer_id, "ORD-1", "2026-12-01T10:00:00")
    response = post_with_csrf(
        client, "/admin", {"action": "delete_customer", "customer_id": str(customer_id)}, get_path="/admin"
    )
    assert b"can&#39;t be deleted" in response.data or b"can't be deleted" in response.data
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 1


def test_buyer_without_orders_is_deleted_with_its_draft(client, db):
    login(client)
    customer_id = _customer(db, "No Orders")
    with db() as conn:
        conn.execute(
            "INSERT INTO drafts (customer_id, items_json, created_at, updated_at) VALUES (?, '[]', 'x', 'x')",
            (customer_id,),
        )
        conn.commit()
    post_with_csrf(client, "/admin", {"action": "delete_customer", "customer_id": str(customer_id)}, get_path="/admin")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0


def test_orders_of_a_deleted_buyer_stay_visible(client, db):
    login(client)
    _order(db, 9999, "ORD-ORPHAN", "2026-12-01T10:00:00")
    assert b"ORD-ORPHAN" in client.get("/orders?view=history").data
    assert b"ORD-ORPHAN" in client.get("/orders-mobile").data


def _add_user(db, name, role="user", password="Passw0rd123!"):
    with db() as conn:
        conn.execute(
            "INSERT INTO users (name, email, role, password, created_at) VALUES (?, ?, ?, ?, 'x')",
            (name, f"{name}@example.com", role, generate_password_hash(password)),
        )
        conn.commit()
        return conn.execute("SELECT id FROM users WHERE name = ?", (name,)).fetchone()[0]


def test_deleted_user_is_signed_out(app_module, db):
    user_id = _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", "Passw0rd123!")
    assert client.get("/customers").status_code == 200
    with db() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    response = client.get("/customers")
    assert response.status_code == 302 and response.headers["Location"].endswith("/login")


def test_password_reset_signs_out_other_devices(app_module, db):
    user_id = _add_user(db, "sales1")
    phone = app_module.app.test_client()
    login(phone, "sales1", "Passw0rd123!")
    admin = app_module.app.test_client()
    login(admin)
    post_with_csrf(
        admin, "/admin",
        {"action": "reset_user_password", "user_id": str(user_id), "new_password": "NewSecret1"},
        get_path="/admin",
    )
    assert phone.get("/customers").status_code == 302
    assert admin.get("/admin").status_code == 200
    login(phone, "sales1", "NewSecret1")
    assert phone.get("/customers").status_code == 200


def test_role_change_applies_without_signing_in_again(app_module, db):
    user_id = _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", "Passw0rd123!")
    assert client.get("/admin").status_code == 302
    with db() as conn:
        conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (user_id,))
        conn.commit()
    assert client.get("/admin").status_code == 200


def test_user_rules(client, db):
    login(client)
    _add_user(db, "sales1")

    def add(name, password):
        return post_with_csrf(
            client, "/admin",
            {"action": "add_user", "user_name": name, "user_email": f"{name}-2@example.com",
             "user_role": "superuser", "user_password": password},
            get_path="/admin",
        )

    assert b"already a user called" in add("Sales1", "Passw0rd123!").data
    assert b"at least 6 characters" in add("sales2", "abc").data
    add("sales3", "Passw0rd123!")
    with db() as conn:
        assert conn.execute("SELECT role FROM users WHERE name = 'sales3'").fetchone()[0] == "user"
        admin_id = conn.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()[0]
    response = post_with_csrf(
        client, "/admin",
        {"action": "update_user_role", "user_id": str(admin_id), "user_role": "user"},
        get_path="/admin",
    )
    assert b"only admin" in response.data
    with db() as conn:
        assert conn.execute("SELECT role FROM users WHERE id = ?", (admin_id,)).fetchone()[0] == "admin"


def test_login_cookie_is_secure_over_https_only(app_module):
    client = app_module.app.test_client()
    token = extract_csrf(client.get("/login").data.decode())
    plain = client.post("/login", data={"username": "admin", "password": "Adminpass123!", "csrf_token": token})
    cookie = plain.headers["Set-Cookie"]
    assert "Secure" not in cookie and "SameSite=Lax" in cookie and "HttpOnly" in cookie

    client = app_module.app.test_client()
    https = {"X-Forwarded-Proto": "https"}
    token = extract_csrf(client.get("/login", headers=https).data.decode())
    secure = client.post(
        "/login", data={"username": "admin", "password": "Adminpass123!", "csrf_token": token}, headers=https
    )
    assert "Secure" in secure.headers["Set-Cookie"]
    assert "Strict-Transport-Security" in secure.headers


def test_catalogue_change_reaches_other_workers(client, db, app_module):
    login(client)
    customer_id = _customer(db)
    with db() as conn:
        conn.execute("INSERT INTO products (sku, title, price, category, is_active) VALUES ('A-1', 'First', 5, 'Cat', 1)")
        conn.commit()
    assert b"A-1" in client.get(f"/catalog/{customer_id}").data
    # Another worker adds a product and bumps the shared version.
    with db() as conn:
        conn.execute("INSERT INTO products (sku, title, price, category, is_active) VALUES ('B-2', 'Second', 5, 'Cat', 1)")
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('catalog_version', '7') "
            "ON CONFLICT(key) DO UPDATE SET value = '7'"
        )
        conn.commit()
    assert b"B-2" in client.get(f"/catalog/{customer_id}").data


def test_mark_all_notifications_read(client, db):
    login(client)
    with db() as conn:
        for index in range(3):
            conn.execute(
                "INSERT INTO notifications (title, message, audience_role, priority, created_at) "
                "VALUES (?, 'M', 'all', 'info', '2026-12-03T09:00:00')",
                (f"N{index}",),
            )
        conn.commit()
    token = extract_csrf(client.get("/").data.decode())
    assert client.post("/notifications/read-all", headers={"X-CSRFToken": token}).status_code == 200
    feed = client.get("/notifications").get_json()["notifications"]
    assert len(feed) == 3 and all(item["is_read"] for item in feed)


def test_currency_setting_is_used_on_buyer_and_order_screens(client, db):
    login(client)
    customer_id = _customer(db)
    _order(db, customer_id, "ORD-1", "2026-12-01T10:00:00")
    post_with_csrf(
        client, "/admin",
        {"action": "save_settings", "settings_keys": "currency_symbol", "currency_symbol": "AED"},
        get_path="/admin",
    )
    for path in ("/customers", "/orders?view=history", "/orders-mobile", "/"):
        html = client.get(path).data.decode()
        assert "AED" in html and "SAR" not in html, path


# ---- backups ----------------------------------------------------------------

def test_backup_is_a_complete_copy_and_old_ones_are_pruned(app_module, db, tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setattr(app_module.backups, "KEEP", 3)
    _customer(db, "Keep Me")
    paths = []
    for day in range(1, 6):
        paths.append(app_module.backups.create_backup(f"2026-12-0{day}"))
    kept = app_module.backups.list_backups()
    assert len(kept) == 3
    assert kept[0]["name"].startswith("backup-2026-12-05")
    copy = sqlite3.connect(kept[0]["path"])
    assert copy.execute("SELECT name FROM customers").fetchone()[0] == "Keep Me"
    copy.close()


def test_daily_backup_runs_once_per_day(app_module, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_BACKUP", "on")
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setattr(app_module.backups, "_checked_day", None)
    ran = []

    class Inline:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(app_module.backups.threading, "Thread", Inline)
    assert app_module.backups.ensure_daily_backup("2026-12-03", after=lambda: ran.append(1)) is True
    assert app_module.backups.ensure_daily_backup("2026-12-03") is False
    # A second worker (fresh memory) sees today's file and does nothing.
    monkeypatch.setattr(app_module.backups, "_checked_day", None)
    assert app_module.backups.ensure_daily_backup("2026-12-03") is False
    assert len(app_module.backups.list_backups()) == 1 and ran == [1]


def test_admin_can_back_up_now(client, db, tmp_path, monkeypatch, app_module):
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "bk"))
    login(client)
    response = post_with_csrf(client, "/admin", {"action": "backup_now"}, get_path="/admin")
    assert b"Backup saved." in response.data
    assert len(app_module.backups.list_backups()) == 1

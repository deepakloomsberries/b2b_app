"""My account, "salesmen see only their own orders", and Admin > Insights."""
import re
from datetime import date, datetime, timezone

from werkzeug.security import generate_password_hash

from conftest import extract_csrf, login, post_with_csrf

PASSWORD = "Passw0rd123!"


def _add_user(db, name, role="user", password=PASSWORD):
    with db() as conn:
        conn.execute(
            "INSERT INTO users (name, email, role, password, created_at) VALUES (?, ?, ?, ?, 'x')",
            (name, f"{name}@example.com", role, generate_password_hash(password)),
        )
        conn.commit()


def _customer(db, name="C0100-Al Test Trading", city="Riyadh"):
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, address, city, created_at) "
            "VALUES (?, '0551234567', '1 Road', ?, '2026-01-01T00:00:00')",
            (name, city),
        )
        conn.commit()
        return conn.execute("SELECT id FROM customers WHERE name = ?", (name,)).fetchone()[0]


def _order(db, customer_id, number, created_at, seller="admin", amount=100.0, status="submitted",
           sku="SKU-1", qty=1):
    """One order with a single line worth `amount`."""
    with db() as conn:
        conn.execute(
            "INSERT INTO orders (order_number, customer_id, created_at, submitted_by, order_status) "
            "VALUES (?, ?, ?, ?, ?)",
            (number, customer_id, created_at, seller, status),
        )
        order_id = conn.execute("SELECT id FROM orders WHERE order_number = ?", (number,)).fetchone()[0]
        conn.execute(
            "INSERT INTO order_items (order_id, sku, title_snapshot, price_snapshot, qty) VALUES (?, ?, ?, ?, ?)",
            (order_id, sku, f"BRAND | Product {sku}", amount / qty, qty),
        )
        conn.commit()


def _freeze(monkeypatch, app_module, utc_moment):
    moment = datetime.fromisoformat(utc_moment).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(app_module.timeutil, "local_now", lambda tz: moment.astimezone(tz))


def _insights(app_module, db, period):
    with app_module.app.test_request_context():
        with db() as conn:
            return app_module.build_insights(conn, period)


def _columns(html):
    return len(re.findall(r'class="chart-col[ "]', html))


def _kpi(data, label):
    return next(item for item in data["kpis"] if item["label"] == label)


# ---- My account ---------------------------------------------------------------

def _change_password(client, current, new, confirm=None):
    return post_with_csrf(
        client, "/account",
        {"current_password": current, "new_password": new, "confirm_password": new if confirm is None else confirm},
    )


def test_account_page_shows_who_is_signed_in(app_module, db):
    _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    html = client.get("/account").data.decode()
    assert "sales1" in html and "sales1@example.com" in html
    assert 'name="current_password"' in html


def test_account_needs_a_login(client):
    response = client.get("/account")
    assert response.status_code == 302 and response.headers["Location"].endswith("/login")


def test_wrong_current_password_changes_nothing(app_module, db):
    _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    response = _change_password(client, "not-my-password", "BrandNew123")
    assert b"Your current password is not right." in response.data
    other = app_module.app.test_client()
    login(other, "sales1", PASSWORD)
    assert other.get("/customers").status_code == 200  # old password still works


def test_new_password_must_match_and_be_long_enough(app_module, db):
    _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    assert b"do not match" in _change_password(client, PASSWORD, "BrandNew123", "BrandNew124").data
    assert b"at least 6 characters" in _change_password(client, PASSWORD, "abc").data
    assert b"different from the current one" in _change_password(client, PASSWORD, PASSWORD).data
    other = app_module.app.test_client()
    login(other, "sales1", PASSWORD)
    assert other.get("/customers").status_code == 200


def test_changing_password_keeps_this_device_and_signs_out_the_others(app_module, db):
    _add_user(db, "sales1")
    phone = app_module.app.test_client()
    laptop = app_module.app.test_client()
    login(phone, "sales1", PASSWORD)
    login(laptop, "sales1", PASSWORD)
    response = _change_password(phone, PASSWORD, "BrandNew123")
    assert b"Password changed" in response.data
    assert phone.get("/customers").status_code == 200       # still signed in here
    assert laptop.get("/customers").status_code == 302      # signed out there
    login(laptop, "sales1", PASSWORD)
    assert laptop.get("/customers").status_code == 302      # the old password is dead
    login(laptop, "sales1", "BrandNew123")
    assert laptop.get("/customers").status_code == 200


# ---- Salesmen see only their own orders ---------------------------------------

def _two_salesmen(app_module, db):
    _add_user(db, "sales1")
    _add_user(db, "sales2")
    customer_id = _customer(db)
    now = datetime.utcnow().isoformat()
    _order(db, customer_id, "ORD-MINE", now, seller="sales1", amount=100)
    _order(db, customer_id, "ORD-THEIRS", now, seller="sales2", amount=900)
    with db() as conn:
        conn.execute("INSERT INTO products (sku, title, price, category, is_active) VALUES ('SKU-1', 'T', 10, 'C', 1)")
        conn.execute("INSERT INTO stock (sku, stock_qty) VALUES ('SKU-1', 50)")
        conn.commit()
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    return client, customer_id


def _only_own_orders(app_module):
    admin = app_module.app.test_client()
    login(admin)
    post_with_csrf(
        admin, "/admin",
        {"action": "save_settings", "settings_keys": "salesman_scope", "salesman_scope": "own"},
        get_path="/admin",
    )
    return admin


def test_salesmen_see_every_order_unless_the_setting_is_changed(app_module, db):
    client, customer_id = _two_salesmen(app_module, db)
    assert client.get("/orders/ORD-THEIRS/items").status_code == 200
    assert b"ORD-THEIRS" in client.get("/orders").data
    home = client.get("/").data.decode()
    assert "Orders this month" in home and "1,000.00" in home


def test_own_scope_hides_other_salesmens_orders_everywhere(app_module, db):
    client, customer_id = _two_salesmen(app_module, db)
    _only_own_orders(app_module)

    for path in ("/orders", "/orders-mobile", f"/customers/{customer_id}"):
        page = client.get(path).data
        assert b"ORD-MINE" in page, path
        assert b"ORD-THEIRS" not in page, path

    home = client.get("/").data.decode()
    assert "My orders this month" in home and "My sales this month" in home
    assert "100.00" in home and "1,000.00" not in home and "900.00" not in home

    assert client.get("/orders/ORD-MINE/items").status_code == 200
    assert client.get("/orders/ORD-THEIRS/items").status_code == 404
    assert client.get("/orders/ORD-MINE/pdf").headers["Content-Type"] == "application/pdf"
    assert client.get("/orders/ORD-THEIRS/pdf").status_code == 302
    assert client.get("/orders/ORD-THEIRS/placed").status_code == 302
    assert client.get("/orders/ORD-THEIRS/download").status_code == 302

    token = extract_csrf(client.get("/customers").data.decode())
    response = client.post("/orders/ORD-THEIRS/reorder", data={"csrf_token": token})
    assert response.status_code == 302
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0  # nothing was copied


def test_own_scope_does_not_limit_admin_or_warehouse(app_module, db):
    _two_salesmen(app_module, db)
    admin = _only_own_orders(app_module)
    assert b"ORD-MINE" in admin.get("/orders").data and b"ORD-THEIRS" in admin.get("/orders").data
    _add_user(db, "store1", role="warehouse")
    warehouse = app_module.app.test_client()
    login(warehouse, "store1", PASSWORD)
    assert warehouse.get("/orders/ORD-THEIRS/items").status_code == 200
    assert b"ORD-THEIRS" in warehouse.get("/orders").data


def test_cancelled_orders_do_not_count_as_sales_on_home(client, db):
    login(client)
    customer_id = _customer(db)
    now = datetime.utcnow().isoformat()
    _order(db, customer_id, "ORD-OK", now, amount=250)
    _order(db, customer_id, "ORD-X", now, amount=4000, status="cancelled")
    home = client.get("/").data.decode()
    assert "250.00" in home and "4,250.00" not in home


# ---- Insights -----------------------------------------------------------------

def test_insights_totals_compare_with_the_period_before(app_module, db, monkeypatch):
    _freeze(monkeypatch, app_module, "2026-12-03T09:00:00")
    _add_user(db, "sales1")
    _add_user(db, "sales2")
    first = _customer(db, "C0001-First Shop")
    second = _customer(db, "C0002-Second Shop", city="Jeddah")
    _customer(db, "C0003-Never Ordered")
    # This period (4 Nov - 3 Dec)
    _order(db, first, "A1", "2026-12-01T08:00:00", seller="sales1", amount=600, qty=6)
    _order(db, first, "A2", "2026-11-20T08:00:00", seller="sales1", amount=300, sku="SKU-2", qty=3)
    _order(db, second, "A3", "2026-11-10T08:00:00", seller="admin", amount=100, qty=1)
    _order(db, second, "A4", "2026-11-11T08:00:00", seller="admin", amount=5000, status="cancelled")
    # The 30 days before (5 Oct - 3 Nov)
    _order(db, first, "B1", "2026-10-20T08:00:00", seller="sales1", amount=500, qty=5)
    # Older than both
    _order(db, first, "C1", "2026-08-01T08:00:00", seller="sales1", amount=7000)

    data = _insights(app_module, db, "30d")
    assert data["range_label"] == "4 Nov – 3 Dec 2026"
    assert data["versus"] == "the 30 days before"

    sales = _kpi(data, "Sales")
    assert sales["value"] == 1000 and sales["before"] == 500 and sales["change"] == 100.0
    assert sales["note"] == "10 units"
    orders = _kpi(data, "Orders")
    assert orders["value"] == 3 and orders["before"] == 1 and orders["change"] == 200.0
    average = _kpi(data, "Average order")
    assert round(average["value"], 2) == 333.33 and average["change"] == -33.3
    buyers = _kpi(data, "Buyers who ordered")
    assert buyers["value"] == 2 and buyers["before"] == 1
    assert buyers["note"] == "1 for the first time"  # Second Shop; First Shop ordered back in August

    assert data["unit"] == "day" and len(data["buckets"]) == 30
    assert sum(bucket["revenue"] for bucket in data["buckets"]) == 1000
    assert data["buckets"][-1]["title"] == "Thu 3 Dec 2026"
    assert data["buckets"][data["peak_index"]]["title"] == "Tue 1 Dec 2026"
    assert [tick["label"] for tick in data["axis"]] == ["0", "200", "400", "600"]

    assert [(item["sku"], item["revenue"], item["units"]) for item in data["top_products"]] == [
        ("SKU-1", 700, 7), ("SKU-2", 300, 3)]
    assert [(buyer["name"], buyer["revenue"], buyer["share"]) for buyer in data["top_buyers"]] == [
        ("First Shop", 900, 90.0), ("Second Shop", 100, 10.0)]
    # Everyone who sells is listed, including a salesman with nothing this period.
    assert [(rep["name"], rep["orders"], rep["revenue"]) for rep in data["salesmen"]] == [
        ("sales1", 2, 900), ("admin", 1, 100), ("sales2", 0, 0)]
    assert data["never_ordered"] == 1
    assert data["quiet_buyers"] == []  # both shops ordered within 30 days


def test_insights_days_are_local_days(app_module, db, monkeypatch):
    _freeze(monkeypatch, app_module, "2026-12-03T09:00:00")
    customer_id = _customer(db)
    # 22:30 UTC on 2 Dec is already 01:30 on 3 Dec in Riyadh.
    _order(db, customer_id, "LATE", "2026-12-02T22:30:00", amount=80)
    data = _insights(app_module, db, "30d")
    assert data["buckets"][-1]["revenue"] == 80 and data["buckets"][-2]["revenue"] == 0


def test_insight_periods_and_their_comparisons(app_module):
    window = app_module._insight_window
    today = date(2026, 12, 3)
    assert window("month", today)[:4] == (date(2026, 12, 1), today, date(2026, 11, 1), date(2026, 11, 3))
    assert window("last_month", today)[:4] == (
        date(2026, 11, 1), date(2026, 11, 30), date(2026, 10, 1), date(2026, 10, 31))
    assert window("12w", today)[:4] == (date(2026, 9, 11), today, date(2026, 6, 19), date(2026, 9, 10))
    assert window("year", today)[:4] == (date(2026, 1, 1), today, date(2025, 1, 1), date(2025, 12, 3))
    assert window("anything else", today)[:2] == (date(2026, 11, 4), today)
    # The 31st has no "same day" in a shorter month: compare with that whole month.
    assert window("month", date(2026, 3, 31))[2:4] == (date(2026, 2, 1), date(2026, 2, 28))
    # January looks back across the year boundary.
    assert window("last_month", date(2027, 1, 15))[:4] == (
        date(2026, 12, 1), date(2026, 12, 31), date(2026, 11, 1), date(2026, 11, 30))


def test_insight_charts_group_long_periods(app_module):
    unit, buckets = app_module._insight_buckets("12w", date(2026, 9, 11), date(2026, 12, 3))
    assert unit == "week" and len(buckets) == 12
    assert buckets[0]["title"] == "11 – 17 Sep 2026" and buckets[-1]["title"] == "27 Nov – 3 Dec 2026"
    unit, buckets = app_module._insight_buckets("year", date(2026, 1, 1), date(2026, 12, 3))
    assert unit == "month" and [bucket["label"] for bucket in buckets][:2] == ["Jan", "Feb"]
    assert len(buckets) == 12 and buckets[-1]["end"] == date(2026, 12, 3)
    unit, buckets = app_module._insight_buckets("last_month", date(2026, 11, 1), date(2026, 11, 30))
    assert unit == "day" and len(buckets) == 30
    assert buckets[-1]["show_label"]  # the newest column is always named


def test_chart_axis_uses_round_numbers(app_module):
    assert app_module._axis_ticks(6340) == [0, 2000, 4000, 6000, 8000]
    assert app_module._axis_ticks(12500) == [0, 2500, 5000, 7500, 10000, 12500]
    assert app_module._axis_ticks(0) == [0.0, 1.0]
    assert app_module._axis_label(0, 50000) == "0"
    assert app_module._axis_label(12500, 12500) == "12.5K"
    assert app_module._axis_label(2000, 8000) == "2,000"
    assert app_module._axis_label(1500000, 2000000) == "1.5M"


def test_buyers_who_stopped_ordering_are_listed_for_follow_up(app_module, db, monkeypatch):
    _freeze(monkeypatch, app_module, "2026-12-03T09:00:00")
    quiet_big = _customer(db, "C0001-Quiet Big")
    quiet_small = _customer(db, "C0002-Quiet Small")
    active = _customer(db, "C0003-Active")
    _order(db, quiet_big, "Q1", "2026-09-01T08:00:00", amount=9000)
    _order(db, quiet_small, "Q2", "2026-10-01T08:00:00", amount=200)
    _order(db, active, "Q3", "2026-11-30T08:00:00", amount=50)
    data = _insights(app_module, db, "30d")
    assert [(buyer["name"], buyer["days"]) for buyer in data["quiet_buyers"]] == [
        ("Quiet Big", 93), ("Quiet Small", 63)]
    assert data["quiet_total"] == 2 and data["never_ordered"] == 0


def test_insights_section_renders_and_switches_period(client, db):
    login(client)
    html = client.get("/admin").data.decode()
    assert "No orders in this period" in html and 'id="sales-chart"' not in html

    customer_id = _customer(db)
    _order(db, customer_id, "ORD-1", datetime.utcnow().isoformat(), amount=1234.5)
    html = client.get("/admin").data.decode()
    assert 'id="sales-chart"' in html and "Sales by day" in html
    assert _columns(html) == 30
    assert "SAR 1,234.50" in html
    assert "Show these numbers as a table" in html
    assert 'href="/admin?period=year#insights"' in html

    html = client.get("/admin?period=year").data.decode()
    assert "Sales by month" in html and "compared with the same period last year" in html
    html = client.get("/admin?period=12w").data.decode()
    assert "Sales by week" in html and _columns(html) == 12
    assert "Sales by day" in client.get("/admin?period=nonsense").data.decode()


def test_insights_are_for_admins_only(app_module, db):
    _add_user(db, "sales1")
    client = app_module.app.test_client()
    login(client, "sales1", PASSWORD)
    assert client.get("/admin?period=year").status_code == 302

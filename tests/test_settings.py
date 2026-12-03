"""Admin > Settings, pictures and the redesigned Admin page."""
import base64
import io
import json
import os
import re
import zlib

from conftest import extract_csrf, login, post_with_csrf

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _setting(db, key):
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _save(client, data):
    payload = {"action": "save_settings", **data}
    return post_with_csrf(client, "/admin", payload, get_path="/admin")


def test_section_save_only_touches_its_own_keys(client, db):
    login(client)
    _save(client, {"settings_keys": "vat_rate", "vat_rate": "10"})
    _save(client, {"settings_keys": "brand_name,accent", "brand_name": "Acme Linen", "accent": "ocean"})
    assert _setting(db, "brand_name") == "Acme Linen"
    assert _setting(db, "accent") == "ocean"
    assert float(_setting(db, "vat_rate")) == 10.0  # untouched by the brand card
    html = client.get("/admin").data.decode()
    assert "<title>Admin · Acme Linen Sales</title>" in html
    assert 'data-accent="ocean"' in html


def test_unticked_checkbox_in_a_card_is_saved_as_off(client, db):
    login(client)
    _save(client, {"settings_keys": "show_mfr", "show_mfr": "off"})
    _save(client, {"settings_keys": "show_sku,show_mfr", "show_mfr": "on"})
    assert _setting(db, "show_sku") == "off"  # not sent = unticked
    assert _setting(db, "show_mfr") == "on"


def test_post_without_settings_keys_updates_only_sent_keys(client, db):
    login(client)
    _save(client, {"settings_keys": "currency_symbol", "currency_symbol": "AED"})
    _save(client, {"vat_rate": "20"})
    assert float(_setting(db, "vat_rate")) == 20.0
    assert _setting(db, "currency_symbol") == "AED"


def test_invalid_setting_values_are_rejected_with_a_message(client, db):
    login(client)
    response = _save(
        client,
        {
            "settings_keys": "category_display,brand_logo_url,company_email",
            "category_display": "huge",
            "brand_logo_url": "javascript:alert(1)",
            "company_email": "not-an-email",
        },
    )
    assert _setting(db, "category_display") is None
    assert _setting(db, "brand_logo_url") is None
    assert _setting(db, "company_email") is None
    assert b"Some settings were not saved" in response.data


def test_order_number_prefix_is_cleaned_and_used(client, db, app_module):
    login(client)
    _save(client, {"settings_keys": "order_number_prefix", "order_number_prefix": "dn t!"})
    assert _setting(db, "order_number_prefix") == "DNT"
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, address, created_at) VALUES ('Cust', '1', 'a', datetime('now'))"
        )
        conn.execute("INSERT INTO products (sku, title, price, is_active) VALUES ('SKU-1', 'Widget', 10, 1)")
        conn.execute("INSERT INTO stock (sku, stock_qty) VALUES ('SKU-1', 10)")
        conn.commit()
        customer_id = conn.execute("SELECT id FROM customers").fetchone()[0]
    post_with_csrf(
        client,
        "/place_order",
        {"customer_id": str(customer_id), "items_json": json.dumps([{"sku": "SKU-1", "qty": 1}]), "order_remarks": ""},
        get_path=f"/catalog/{customer_id}",
    )
    with db() as conn:
        order_number = conn.execute("SELECT order_number FROM orders").fetchone()["order_number"]
    assert re.fullmatch(r"DNT-\d{8}-\d{4}", order_number)


def test_admin_actions_return_to_their_section(client, db):
    login(client)
    token = extract_csrf(client.get("/admin").data.decode())
    response = client.post(
        "/admin",
        data={
            "csrf_token": token,
            "action": "save_settings",
            "settings_keys": "currency_symbol",
            "currency_symbol": "SAR",
            "return_section": "settings/pricing",
        },
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/admin#settings/pricing")

    token = extract_csrf(client.get("/admin").data.decode())
    response = client.post("/admin", data={"csrf_token": token, "action": "bulk_delete_products"})
    assert response.headers["Location"].endswith("/admin#products")


def _seed_catalogue(db, subcategory_image=None):
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, address, created_at) VALUES ('Cust', '1', 'a', datetime('now'))"
        )
        conn.execute(
            "INSERT INTO products (sku, title, price, category, subcategory, sub_subcategory, image_url, is_active) "
            "VALUES ('SKU-1', 'Towel', 10, 'Towels', 'Bath Towel', 'Large', 'https://img.example/towel.jpg', 1)"
        )
        conn.execute(
            "INSERT INTO subcategories (name, category_name, image_url) VALUES ('Bath Towel', 'Towels', ?)",
            (subcategory_image,),
        )
        conn.commit()
        return conn.execute("SELECT id FROM customers").fetchone()[0]


def test_subcategory_without_picture_uses_a_product_photo(client, db):
    login(client)
    customer_id = _seed_catalogue(db)
    html = client.get(f"/catalog/{customer_id}").data.decode()
    card = html[html.find('data-subcategory="Bath Towel"') - 200: html.find('data-subcategory="Bath Towel"') + 400]
    # shown as its phone-sized copy (/img/...?src=<the product photo>)
    assert "cat-card" in card and "src=https%3A%2F%2Fimg.example%2Ftowel.jpg" in card

    _save(client, {"settings_keys": "photo_fallback", "photo_fallback": "off"})
    html = client.get(f"/catalog/{customer_id}").data.decode()
    chip = html[html.find('data-subcategory="Bath Towel"') - 120: html.find('data-subcategory="Bath Towel"') + 200]
    assert 'class="chip subcategory-chip"' in chip
    assert "towel.jpg" not in chip


def test_uploaded_subcategory_picture_wins_over_product_photo(client, db):
    login(client)
    customer_id = _seed_catalogue(db, subcategory_image="https://img.example/uploaded.jpg")
    html = client.get(f"/catalog/{customer_id}").data.decode()
    card = html[html.find('data-subcategory="Bath Towel"'): html.find('data-subcategory="Bath Towel"') + 400]
    assert "uploaded.jpg" in card


def test_category_chips_setting(client, db):
    login(client)
    customer_id = _seed_catalogue(db)
    _save(client, {"settings_keys": "category_display", "category_display": "chips"})
    html = client.get(f"/catalog/{customer_id}").data.decode()
    assert 'class="chip category-chip" data-category="Towels"' in html


def test_picture_upload_accepts_real_images_only(client, db, app_module, tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "UPLOAD_IMAGE_DIR", str(tmp_path / "uploads"))
    login(client)
    with db() as conn:
        conn.execute("INSERT INTO categories (name) VALUES ('Towels')")
        conn.commit()

    def upload(content, filename):
        token = extract_csrf(client.get("/admin").data.decode())
        return client.post(
            "/admin",
            data={
                "csrf_token": token,
                "action": "add_category_image",
                "category_name": "Towels",
                "category_image_file": (io.BytesIO(content), filename),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    response = upload(b"<html><script>alert(1)</script></html>", "evil.png")
    assert b"Please upload a JPG, PNG, WebP or GIF picture." in response.data
    with db() as conn:
        assert conn.execute("SELECT image_url FROM categories WHERE name = 'Towels'").fetchone()[0] is None

    upload(PNG_1PX, "towel.png")
    with db() as conn:
        url = conn.execute("SELECT image_url FROM categories WHERE name = 'Towels'").fetchone()[0]
    assert url.startswith("/static/uploads/images/category-") and url.endswith(".png")
    assert os.path.exists(tmp_path / "uploads" / os.path.basename(url))


def test_buyer_defaults_and_groups_feed_the_add_buyer_form(client, db):
    login(client)
    _save(
        client,
        {
            "settings_keys": "default_phone_code,default_country,buyer_groups",
            "default_phone_code": "+971",
            "default_country": "UAE",
            "buyer_groups": "Retail\nWholesale, retail",
        },
    )
    assert _setting(db, "buyer_groups") == "Retail\nWholesale"
    html = client.get("/customers/new").data.decode()
    assert 'value="+971"' in html and 'value="UAE"' in html
    assert '<option value="wholesale">Wholesale</option>' in html


def _pdf_text(pdf):
    text = b""
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, re.S):
        chunk = match.group(1).strip()
        try:
            if chunk.endswith(b"~>"):
                chunk = base64.a85decode(chunk[:-2])
            text += zlib.decompress(chunk)
        except Exception:
            continue
    return text


def test_quotation_pdf_shows_company_details_and_terms(client, db):
    login(client)
    _save(
        client,
        {
            "settings_keys": "company_name,company_vat_number,quotation_notes,quotation_valid_days",
            "company_name": "Donetella Trading Co.",
            "company_vat_number": "300123456700003",
            "quotation_notes": "Payment within 30 days.",
            "quotation_valid_days": "30",
        },
    )
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, address, created_at) VALUES ('Cust', '1', 'a', datetime('now'))"
        )
        conn.execute("INSERT INTO products (sku, title, price, is_active) VALUES ('SKU-1', 'Widget', 10, 1)")
        conn.commit()
        customer_id = conn.execute("SELECT id FROM customers").fetchone()[0]
    token = extract_csrf(client.get(f"/catalog/{customer_id}").data.decode())
    response = client.post(
        "/quotation",
        data={"csrf_token": token, "customer_id": str(customer_id), "items_json": json.dumps([{"sku": "SKU-1", "qty": 2}])},
    )
    assert response.headers["Content-Type"] == "application/pdf"
    text = _pdf_text(response.data)
    assert b"Donetella Trading Co." in text
    assert b"300123456700003" in text
    assert b"Payment within 30 days." in text


def test_admin_page_renders_every_section(client):
    login(client)
    html = client.get("/admin").data.decode()
    for section in ["overview", "catalogue", "images", "products", "pricing", "customers",
                    "insights", "users", "notifications", "audit", "settings"]:
        assert f'id="admin-panel-{section}"' in html
    assert "Google Sheets isn" in html  # credentials are not configured in tests

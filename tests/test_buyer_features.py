"""Buyer page, order again, order PDF and the refresh-safe confirmation."""
import json

from conftest import extract_csrf, login, post_with_csrf


def _seed(db):
    with db() as conn:
        conn.execute(
            "INSERT INTO customers (name, phone, phone_code, address, city, created_at) "
            "VALUES ('C0100-Al Test Trading', '0551234567', '+966', '1 Road', 'Riyadh', '2026-01-01T00:00:00')"
        )
        customer_id = conn.execute("SELECT id FROM customers").fetchone()[0]
        for sku, title, active in (("SKU-1", "BRAND | Towel | Large", 1), ("SKU-2", "BRAND | Robe", 1), ("SKU-OLD", "Gone", 0)):
            conn.execute(
                "INSERT INTO products (sku, title, price, category, is_active) VALUES (?, ?, 10, 'Bath', ?)",
                (sku, title, active),
            )
            conn.execute("INSERT INTO stock (sku, stock_qty) VALUES (?, 50)", (sku,))
        conn.execute(
            "INSERT INTO orders (order_number, customer_id, created_at, submitted_by) "
            "VALUES ('ORD-A', ?, '2026-11-01T08:00:00', 'admin')",
            (customer_id,),
        )
        order_id = conn.execute("SELECT id FROM orders WHERE order_number = 'ORD-A'").fetchone()[0]
        for sku, qty in (("SKU-1", 3), ("SKU-2", 1), ("SKU-OLD", 5)):
            conn.execute(
                "INSERT INTO order_items (order_id, sku, title_snapshot, price_snapshot, qty) VALUES (?, ?, ?, 10, ?)",
                (order_id, sku, sku, qty),
            )
        conn.commit()
    return customer_id


def test_buyer_page_shows_history_totals_and_contact_links(client, db):
    login(client)
    customer_id = _seed(db)
    html = client.get(f"/customers/{customer_id}").data.decode()
    assert "Al Test Trading" in html and "ORD-A" in html
    assert "Repeat last order" in html
    assert "https://wa.me/966551234567" in html  # leading 0 dropped after the country code
    assert "SAR</small> 90.00" in html  # lifetime total: (3 + 1 + 5) x 10
    assert "Usually orders" in html


def test_unknown_buyer_goes_back_to_the_list(client, db):
    login(client)
    response = client.get("/customers/999")
    assert response.status_code == 302 and response.headers["Location"].endswith("/customers")


def test_new_buyer_opens_its_page(client, db):
    login(client)
    token = extract_csrf(client.get("/customers/new").data.decode())
    response = client.post("/customers/new", data={"csrf_token": token, "name": "Fresh Shop"})
    assert response.status_code == 302 and "/customers/" in response.headers["Location"]


def test_order_again_fills_the_cart_with_products_still_sold(client, db):
    login(client)
    customer_id = _seed(db)
    with db() as conn:
        conn.execute(
            "INSERT INTO drafts (customer_id, items_json, created_at, updated_at) VALUES (?, ?, 'x', 'x')",
            (customer_id, json.dumps([{"sku": "SKU-2", "qty": 9}])),
        )
        conn.commit()
    response = post_with_csrf(client, "/orders/ORD-A/reorder", {}, get_path=f"/customers/{customer_id}")
    assert b"2 items from ORD-A added to the cart" in response.data
    assert b"1 no longer in the catalogue was left out" in response.data
    with db() as conn:
        drafts = conn.execute("SELECT items_json FROM drafts WHERE customer_id = ?", (customer_id,)).fetchall()
    assert len(drafts) == 1
    assert json.loads(drafts[0]["items_json"]) == [{"sku": "SKU-1", "qty": 3}, {"sku": "SKU-2", "qty": 1}]


def test_catalog_marks_products_ordered_before(client, db):
    login(client)
    customer_id = _seed(db)
    html = client.get(f"/catalog/{customer_id}").data.decode()
    assert 'id="ordered-before-chip"' in html
    ordered = json.loads(html.split("window.catalogOrdered = ")[1].split(";\n")[0])
    assert ordered == {"SKU-1": 1, "SKU-2": 1}  # the discontinued product is left out


def test_ordered_before_is_a_small_button_not_a_category_card(client, db):
    login(client)
    customer_id = _seed(db)
    html = client.get(f"/catalog/{customer_id}").data.decode()
    head, rail = html.split('class="cat-rail category-scroll"', 1)
    rail = rail.split('id="subcategory-scroll"', 1)[0]
    assert 'id="ordered-before-chip"' in head          # beside "Browse all"...
    assert "ordered-before-chip" not in rail            # ...not among the categories
    assert "Ordered before" not in rail


def test_ordered_before_shortcut_can_be_switched_off(client, db):
    login(client)
    customer_id = _seed(db)
    post_with_csrf(
        client, "/admin",
        {"action": "save_settings", "settings_keys": "show_ordered_before"},  # unticked = off
        get_path="/admin",
    )
    html = client.get(f"/catalog/{customer_id}").data.decode()
    assert 'id="ordered-before-chip"' not in html
    assert '"show_ordered_before": false' in html      # also hides the note on products
    # "Order these" on the buyer page still works, so the list itself is still sent.
    ordered = json.loads(html.split("window.catalogOrdered = ")[1].split(";\n")[0])
    assert ordered == {"SKU-1": 1, "SKU-2": 1}


def test_catalog_without_history_has_no_ordered_shortcut(client, db):
    login(client)
    with db() as conn:
        conn.execute("INSERT INTO customers (name, phone, address, created_at) VALUES ('New', '1', 'a', 'x')")
        conn.execute("INSERT INTO products (sku, title, price, category, is_active) VALUES ('S', 'T', 1, 'C', 1)")
        conn.commit()
        customer_id = conn.execute("SELECT id FROM customers").fetchone()[0]
    assert b'id="ordered-before-chip"' not in client.get(f"/catalog/{customer_id}").data


def test_order_pdf_downloads_for_one_order(client, db):
    login(client)
    _seed(db)
    response = client.get("/orders/ORD-A/pdf")
    assert response.headers["Content-Type"] == "application/pdf"
    assert response.headers["Content-Disposition"] == "attachment; filename=ORD-A.pdf"
    assert response.data[:5] == b"%PDF-"
    assert client.get("/orders/NOPE/pdf").status_code == 302


def test_pdf_survives_markup_characters_in_names(client, db):
    login(client)
    customer_id = _seed(db)
    with db() as conn:
        conn.execute("UPDATE customers SET name = 'A & B <Trading>' WHERE id = ?", (customer_id,))
        conn.execute("UPDATE order_items SET title_snapshot = 'Towel <XL> & Robe'")
        conn.commit()
    assert client.get("/orders/ORD-A/pdf").data[:5] == b"%PDF-"


def test_placing_an_order_redirects_to_a_page_that_is_safe_to_refresh(client, db):
    login(client)
    customer_id = _seed(db)
    token = extract_csrf(client.get(f"/catalog/{customer_id}").data.decode())
    response = client.post(
        "/place_order",
        data={"csrf_token": token, "customer_id": str(customer_id),
              "items_json": json.dumps([{"sku": "SKU-1", "qty": 2}]), "order_remarks": ""},
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.endswith("/placed")
    for _ in range(2):  # opening it twice (refresh) places nothing new
        page = client.get(location)
        assert b"Order placed" in page.data and b"20.00" in page.data
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2  # ORD-A + the new one


def test_order_details_offer_reorder_and_pdf(client, db):
    login(client)
    customer_id = _seed(db)
    data = client.get("/orders/ORD-A/items").get_json()
    assert data["reorder_url"] == "/orders/ORD-A/reorder"
    assert data["pdf_url"] == "/orders/ORD-A/pdf"
    assert data["customer_url"] == f"/customers/{customer_id}"

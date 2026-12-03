"""Phone-sized picture copies, cache headers and the "open pages early" rules."""
import io
import os
import re
import secrets
import time

import pytest
from PIL import Image

from conftest import login, post_with_csrf

REMOTE = "https://pictures.example.com/towel(1).jpg?size=big"


def _picture_bytes(width, height, fmt="JPEG", mode="RGB"):
    buffer = io.BytesIO()
    Image.new(mode, (width, height), (200, 120, 90, 128) if mode == "RGBA" else (200, 120, 90)).save(buffer, fmt)
    return buffer.getvalue()


def _product(db, sku="SKU-1", image=REMOTE, second=None):
    with db() as conn:
        conn.execute(
            "INSERT INTO products (sku, title, price, category, is_active, image_url_1, image_url_2) "
            "VALUES (?, 'T', 10, 'Bath', 1, ?, ?)",
            (sku, image, second),
        )
        conn.commit()


@pytest.fixture
def remote(app_module, monkeypatch):
    """Stand-in for picture hosts on the internet: address -> bytes."""
    served = {}
    calls = []

    def fake_fetch(url):
        calls.append(url)
        if url not in served:
            raise ValueError("404")
        return served[url]

    monkeypatch.setattr(app_module.images, "_fetch_remote", fake_fetch)
    app_module.images._failed.clear()
    return served, calls


def _thumb(app_module, src, width=480):
    with app_module.app.test_request_context():
        return app_module.thumb(src, width)


# ---- addresses ------------------------------------------------------------------

def test_picture_address_matches_what_the_browser_builds(app_module):
    src = "https://ex.com/a b/c(1)!*~_.jpg?x=1&y=ü#z"
    # Same as JavaScript: '/img/480?v=1&src=' + encodeURIComponent(src)
    assert _thumb(app_module, src) == (
        "/img/480?v=1&src=https%3A%2F%2Fex.com%2Fa%20b%2Fc(1)!*~_.jpg%3Fx%3D1%26y%3D%C3%BC%23z"
    )
    assert _thumb(app_module, "/static/uploads/images/a.png", 1200) == "/img/1200?v=1&src=%2Fstatic%2Fuploads%2Fimages%2Fa.png"


def test_other_pictures_are_left_alone(app_module):
    assert _thumb(app_module, "") == ""
    assert _thumb(app_module, None) == ""
    assert _thumb(app_module, "images/local.png") == "images/local.png"
    assert _thumb(app_module, "data:image/png;base64,AAAA") == "data:image/png;base64,AAAA"


def test_copies_can_be_switched_off(app_module, monkeypatch):
    monkeypatch.setenv("IMAGE_THUMBNAILS", "off")
    assert _thumb(app_module, REMOTE) == REMOTE


def test_pages_use_the_small_copies(client, db):
    login(client)
    _product(db)
    with db() as conn:
        conn.execute("INSERT INTO categories (name, image_url) VALUES ('Bath', ?)", (REMOTE,))
        conn.execute(
            "INSERT INTO customers (name, phone, address, created_at) VALUES ('Shop', '1', 'a', 'x')"
        )
        conn.commit()
        customer_id = conn.execute("SELECT id FROM customers").fetchone()[0]
    html = client.get(f"/catalog/{customer_id}").data.decode()
    assert 'src="/img/480?v=1&amp;src=https%3A%2F%2Fpictures.example.com%2Ftowel(1).jpg%3Fsize%3Dbig"' in html
    assert "window.thumbVersion = '1'" in html


# ---- the /img route -----------------------------------------------------------------

def test_first_view_sends_the_original_then_the_copy(client, db, app_module, remote):
    served, calls = remote
    served[REMOTE] = _picture_bytes(1600, 1000)
    login(client)
    _product(db)
    address = _thumb(app_module, REMOTE)

    first = client.get(address)
    assert first.status_code == 302 and first.headers["Location"] == REMOTE
    assert first.headers["Cache-Control"] == "no-store"
    assert app_module.images.wait_until_idle()

    second = client.get(address)
    assert second.status_code == 200
    assert second.headers["Content-Type"] == "image/webp"
    assert second.headers["Cache-Control"] == "private, max-age=2592000"
    assert "Set-Cookie" not in second.headers  # pictures do not renew the login cookie
    with Image.open(io.BytesIO(second.data)) as picture:
        assert picture.size == (480, 300)  # same shape, phone width
    assert len(second.data) < len(served[REMOTE])
    assert calls == [REMOTE]  # fetched once, then kept

    large = _thumb(app_module, REMOTE, 1200)
    client.get(large)
    app_module.images.wait_until_idle()
    with Image.open(io.BytesIO(client.get(large).data)) as picture:
        assert picture.size == (1200, 750)


def test_uploaded_pictures_are_copied_from_disk(client, db, app_module):
    folder = os.path.join(app_module.app.static_folder, "uploads", "images")
    os.makedirs(folder, exist_ok=True)
    name = f"test-{secrets.token_hex(6)}.png"
    path = os.path.join(folder, name)
    with open(path, "wb") as handle:
        handle.write(_picture_bytes(900, 900, "PNG", "RGBA"))
    src = f"/static/uploads/images/{name}"
    try:
        login(client)
        with db() as conn:
            conn.execute("INSERT INTO categories (name, image_url) VALUES ('Bath', ?)", (src,))
            conn.commit()
        address = _thumb(app_module, src)
        assert client.get(address).headers["Location"] == src
        app_module.images.wait_until_idle()
        response = client.get(address)
        with Image.open(io.BytesIO(response.data)) as picture:
            assert picture.size == (480, 480) and picture.mode == "RGBA"  # transparency kept
    finally:
        os.remove(path)


def test_only_pictures_the_catalogue_uses_are_fetched(client, db, app_module, remote):
    login(client)
    response = client.get(_thumb(app_module, "https://anything.example.org/x.jpg"))
    assert response.status_code == 404
    assert remote[1] == []
    assert client.get("/img/999?v=1&src=" + REMOTE).status_code == 404
    assert client.get("/img/480?v=1&src=javascript:alert(1)").status_code == 404
    assert client.get("/img/480?v=1").status_code == 404


def test_pictures_need_a_login(client, db, app_module):
    _product(db)
    response = client.get(_thumb(app_module, REMOTE))
    assert response.status_code == 302 and response.headers["Location"].endswith("/login")


def test_a_broken_picture_keeps_showing_the_original(client, db, app_module, remote):
    served, calls = remote
    served[REMOTE] = b"<html>not a picture</html>"
    login(client)
    _product(db)
    address = _thumb(app_module, REMOTE)
    client.get(address)
    app_module.images.wait_until_idle()
    for _ in range(3):
        response = client.get(address)
        assert response.status_code == 302 and response.headers["Location"] == REMOTE
    app_module.images.wait_until_idle()
    assert calls == [REMOTE]  # not retried on every view


def test_an_old_address_moves_to_the_current_round(client, db, app_module):
    login(client)
    _product(db)
    response = client.get("/img/480?v=7&src=" + REMOTE)
    assert response.status_code == 302 and "/img/480?v=1&src=" in response.headers["Location"]


def test_refresh_all_pictures_changes_every_address(client, db, app_module):
    login(client)
    _product(db)
    before = _thumb(app_module, REMOTE)
    page = post_with_csrf(client, "/admin", {"action": "refresh_pictures"}, get_path="/admin")
    assert b"Pictures will be fetched again" in page.data
    after = _thumb(app_module, REMOTE)
    assert before != after and "v=2" in after
    assert "Refresh all pictures" in client.get("/admin").data.decode()


def test_picture_files_never_leave_the_static_folder(app_module, tmp_path):
    with pytest.raises(ValueError):
        app_module.images._read_local("/static/../app.py", app_module.app.static_folder)
    with pytest.raises(ValueError):
        app_module.images._read_local("/static/uploads/../../.env", app_module.app.static_folder)


def test_private_network_addresses_are_refused(app_module, monkeypatch):
    monkeypatch.delenv("IMAGE_FETCH_ALLOW_PRIVATE", raising=False)
    host_is_public = app_module.images._host_is_public
    assert not host_is_public("127.0.0.1")
    assert not host_is_public("10.1.2.3")
    assert not host_is_public("169.254.169.254")
    assert not host_is_public("")
    monkeypatch.setenv("IMAGE_FETCH_ALLOW_PRIVATE", "1")
    assert host_is_public("127.0.0.1")


def test_small_pictures_are_not_enlarged(app_module):
    data = app_module.images.make_thumbnail(_picture_bytes(200, 150), 480)
    with Image.open(io.BytesIO(data)) as picture:
        assert picture.size == (200, 150)


def test_clean_up_keeps_only_current_copies(app_module, tmp_path):
    images = app_module.images
    root = images.cache_dir()
    old = os.path.join(root, "v1", "480", "aa")
    current = os.path.join(root, "v2", "480", "bb")
    os.makedirs(old)
    os.makedirs(current)
    fresh = os.path.join(current, "fresh" + images.EXTENSION)
    stale = os.path.join(current, "stale" + images.EXTENSION)
    leftover = os.path.join(current, "x.webp.123.tmp")
    for path in (os.path.join(old, "a" + images.EXTENSION), fresh, stale, leftover):
        with open(path, "wb") as handle:
            handle.write(b"x")
    long_ago = time.time() - 200 * 86400
    os.utime(stale, (long_ago, long_ago))
    os.utime(leftover, (long_ago, long_ago))
    images.prune(2)
    assert not os.path.exists(os.path.join(root, "v1"))
    assert os.path.exists(fresh)
    assert not os.path.exists(stale) and not os.path.exists(leftover)
    assert images.stats(2)["count"] == 1


def test_pictures_are_prepared_ahead_in_the_background(app_module, db, remote, monkeypatch):
    served, _ = remote
    monkeypatch.setenv("IMAGE_WARMUP", "on")
    _product(db, second="https://pictures.example.com/back.jpg")
    with db() as conn:
        conn.execute("INSERT INTO categories (name, image_url) VALUES ('Bath', 'https://pictures.example.com/cat.png')")
        conn.commit()
    served[REMOTE] = _picture_bytes(1000, 1000)
    served["https://pictures.example.com/cat.png"] = _picture_bytes(800, 800, "PNG")
    served["https://pictures.example.com/back.jpg"] = _picture_bytes(600, 600)
    small, large = app_module.picture_sources()
    # card pictures first; large copies only of each product's main photo
    assert small == ["https://pictures.example.com/cat.png", REMOTE, "https://pictures.example.com/back.jpg"]
    assert large == [REMOTE]
    app_module.images._warm_key = None
    app_module.images.ensure_warmup("1", lambda: 1, app_module.picture_sources, app_module.app.static_folder)
    wanted = [
        app_module.images.cache_path("https://pictures.example.com/cat.png", 480, 1),
        app_module.images.cache_path(REMOTE, 480, 1),
        app_module.images.cache_path("https://pictures.example.com/back.jpg", 480, 1),
        app_module.images.cache_path(REMOTE, 1200, 1),
    ]
    deadline = time.time() + 10
    while time.time() < deadline and not all(os.path.exists(path) for path in wanted):
        time.sleep(0.05)
    assert all(os.path.exists(path) for path in wanted)


# ---- caching of files and pages ----------------------------------------------------

def test_files_with_a_version_are_kept_for_a_year(client):
    html = client.get("/login").data.decode()
    css = re.search(r'href="(/static/css/app\.css\?v=\d+)"', html).group(1)
    assert client.get(css).headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert client.get("/static/icons/icon-192.png").headers["Cache-Control"] == "public, max-age=86400"
    worker = client.get("/service-worker.js")
    assert worker.status_code == 200 and "max-age=0" in worker.headers["Cache-Control"]


def test_page_opened_early_does_not_use_up_a_message(client, db):
    login(client)
    with client.session_transaction() as state:
        state["_flashes"] = [("success", "Saved.")]
    early = client.get("/customers", headers={"X-Prefetch": "1"})
    assert early.status_code == 204
    real = client.get("/customers")
    assert b"Saved." in real.data
    assert client.get("/customers", headers={"X-Prefetch": "1"}).status_code == 200


def test_page_list_is_the_same_in_the_page_and_the_worker():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def rules(name):
        text = open(os.path.join(root, "static", "js", name), encoding="utf-8").read()
        block = text.split("PREFETCHABLE = [", 1)[1].split("];", 1)[0]
        return sorted(re.findall(r"/\^(.*?)\$/", block))

    page, worker = rules("app.js"), rules("service-worker.js")
    assert page == worker and len(page) == 12
    for path in ("\\/logout", "pdf", "download", "export"):
        assert not any(path in rule for rule in page)

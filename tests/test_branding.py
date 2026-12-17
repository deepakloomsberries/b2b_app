def test_login_shows_builtin_donetella_logo(client):
    html = client.get("/login").get_data(as_text=True)
    assert "brand/donetella-logo-white.svg" in html
    assert "brand/donetella-logo.svg" in html


def test_builtin_logo_only_for_donetella_without_upload(app_module):
    settings = {"brand_logo_url": "", "brand_name": "Donetella"}
    assert app_module.uses_builtin_logo(settings)
    assert not app_module.uses_builtin_logo({**settings, "brand_name": "Other Co"})
    assert not app_module.uses_builtin_logo({**settings, "brand_logo_url": "/static/uploads/images/x.png"})


def test_pdf_logo_uses_bundled_png(app_module):
    logo = app_module._pdf_logo({"brand_logo_url": "", "brand_name": "Donetella"})
    assert logo is not None
    assert app_module._pdf_logo({"brand_logo_url": "https://example.com/x.png", "brand_name": "Other"}) is None
    assert app_module._pdf_logo({"brand_logo_url": "/static/../app.py", "brand_name": "Other"}) is None

"""Settings the admin can change from Admin > Settings.

Every setting lives in one registry (SETTINGS) with its type, default and
limits, so the forms, the validation and the rest of the app agree on them.
Values are stored as text in the `settings` table, booleans as "on"/"off"
(the format the app has always used), so older rows keep working.

Reads are cheap: all settings are loaded with one query per request and kept
on flask.g. Saving only touches the keys a form says it manages, so saving
one Settings section never resets another.
"""
import os
import re

from flask import g, has_request_context

import timeutil
from db import get_db


def default_brand_name():
    return os.getenv("APP_BRAND_NAME", "").strip() or "Donetella"


ACCENTS = {
    # name: (label, swatch colour) - the CSS lives in app.css ([data-accent=...]).
    "rose": ("Rose", "#d9707f"),
    "gold": ("Gold", "#c9962a"),
    "sage": ("Sage", "#5f8f6a"),
    "ocean": ("Ocean", "#3f7fb0"),
    "plum": ("Plum", "#8a5aa6"),
}

SETTINGS = {
    # --- Brand ---------------------------------------------------------------
    "brand_name": {"type": "text", "default": "", "max": 40},
    "brand_name_ar": {"type": "text", "default": "دونتيلا", "max": 40},
    "brand_tagline": {"type": "text", "default": "", "max": 120},
    "brand_logo_url": {"type": "url", "default": ""},
    "accent": {"type": "choice", "default": "rose", "choices": list(ACCENTS)},
    # --- Catalogue display ----------------------------------------------------
    "category_display": {"type": "choice", "default": "cards", "choices": ["cards", "chips"]},
    "subcategory_display": {"type": "choice", "default": "auto", "choices": ["auto", "cards", "chips"]},
    "type_display": {"type": "choice", "default": "auto", "choices": ["auto", "cards", "chips"]},
    "photo_fallback": {"type": "choice", "default": "subcategories", "choices": ["off", "subcategories", "all"]},
    "card_size": {"type": "choice", "default": "large", "choices": ["large", "medium", "small"]},
    "product_view": {"type": "choice", "default": "grid", "choices": ["grid", "list"]},
    "show_sku": {"type": "bool", "default": True},
    "show_mfr": {"type": "bool", "default": True},
    "show_cash_price": {"type": "bool", "default": True},
    "show_stock_to_customers": {"type": "bool", "default": True},
    # A small "Ordered before" button in the catalogue plus the "Ordered 3 times" note.
    "show_ordered_before": {"type": "bool", "default": True},
    "low_stock_threshold": {"type": "int", "default": 5, "min": 0, "max": 9999},
    # Internal: raised by Admin > Pictures > "Refresh all pictures" so phones and
    # the server fetch every picture again.
    "image_version": {"type": "int", "default": 1, "min": 1, "max": 1_000_000_000},
    # --- Region ----------------------------------------------------------------
    "timezone": {"type": "choice", "default": timeutil.DEFAULT_TIMEZONE, "choices": list(timeutil.TIMEZONES)},
    # --- Orders & stock -------------------------------------------------------
    "reservation_mode": {"type": "bool", "default": True},
    "allow_oversell": {"type": "bool", "default": False},
    "credit_limit": {"type": "float", "default": 0.0, "min": 0.0, "max": 1_000_000_000.0},
    "order_number_prefix": {"type": "code", "default": "ORD", "max": 8},
    "salesman_scope": {"type": "choice", "default": "all", "choices": ["all", "own"]},
    # --- Signing in -----------------------------------------------------------
    # Days a device stays signed in after it was last used.
    "login_days": {"type": "choice", "default": "30", "choices": ["1", "7", "15", "30", "90"]},
    # --- Pricing & tax --------------------------------------------------------
    "currency_symbol": {"type": "text", "default": "SAR", "max": 10, "required": True},
    "vat_rate": {"type": "float", "default": 15.0, "min": 0.0, "max": 100.0},
    "min_price_percent": {"type": "float", "default": 100.0, "min": 0.0, "max": 100.0},
    # --- Buyers ---------------------------------------------------------------
    "default_phone_code": {"type": "text", "default": "+966", "max": 6, "required": True},
    "default_country": {"type": "text", "default": "Saudi Arabia", "max": 60, "required": True},
    "buyer_groups": {"type": "lines", "default": "Default\nPremium", "max_items": 20, "max": 40},
    # --- Documents (quotation PDF) ---------------------------------------------
    "company_name": {"type": "text", "default": "", "max": 80},
    "company_address": {"type": "multiline", "default": "", "max": 300},
    "company_phone": {"type": "text", "default": "", "max": 40},
    "company_email": {"type": "email", "default": "", "max": 120},
    "company_vat_number": {"type": "text", "default": "", "max": 40},
    "company_cr_number": {"type": "text", "default": "", "max": 40},
    "quotation_valid_days": {"type": "int", "default": 14, "min": 1, "max": 365},
    "quotation_notes": {"type": "multiline", "default": "", "max": 1000},
}

_TRUE = {"on", "1", "true", "yes", "y"}
_CODE_RE = re.compile(r"[^A-Z0-9-]")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
UPLOAD_URL_PREFIX = "/static/uploads/"


class AppSettings(dict):
    """dict with attribute access, so templates can write settings.show_sku."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _to_typed(spec, raw):
    """Stored text -> Python value (falls back to the default on bad data)."""
    kind = spec["type"]
    default = spec["default"]
    if raw is None:
        raw = _stored_default(spec)  # parse the default like a stored value
    if kind == "bool":
        return str(raw).strip().lower() in _TRUE
    if kind == "int":
        try:
            return max(spec["min"], min(spec["max"], int(float(raw))))
        except (TypeError, ValueError):
            return default
    if kind == "float":
        try:
            return max(spec["min"], min(spec["max"], float(raw)))
        except (TypeError, ValueError):
            return default
    if kind == "choice":
        return raw if raw in spec["choices"] else default
    if kind == "lines":
        return [line for line in str(raw).split("\n") if line.strip()]
    return str(raw)


def _stored_default(spec):
    default = spec["default"]
    if spec["type"] == "bool":
        return "on" if default else "off"
    return str(default)


def load_settings(refresh=False):
    """All settings as typed values, read once per request."""
    if has_request_context() and not refresh:
        cached = getattr(g, "_app_settings", None)
        if cached is not None:
            return cached
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    stored = {row["key"]: row["value"] for row in rows}
    values = AppSettings()
    for key, spec in SETTINGS.items():
        values[key] = _to_typed(spec, stored.get(key))
    if not values["brand_name"].strip():
        values["brand_name"] = default_brand_name()
    values["brand_name_is_default"] = not stored.get("brand_name", "").strip()
    # Internal: bumped whenever the catalogue changes (see invalidate_catalog_cache).
    values["catalog_version"] = stored.get("catalog_version", "0")
    values["buyer_group_options"] = [
        (label.strip().lower(), label.strip()) for label in values["buyer_groups"]
    ]
    if has_request_context():
        g._app_settings = values
    return values


def invalidate():
    if has_request_context() and hasattr(g, "_app_settings"):
        del g._app_settings


def _clean(key, spec, raw):
    """Form text -> (stored text, error message or None)."""
    kind = spec["type"]
    value = "" if raw is None else str(raw)
    if kind == "bool":
        return ("on" if value.strip().lower() in _TRUE else "off"), None
    if kind in ("int", "float"):
        try:
            number = float(value.strip())
        except ValueError:
            return None, "must be a number"
        number = max(spec["min"], min(spec["max"], number))
        return (str(int(number)) if kind == "int" else str(number)), None
    if kind == "choice":
        value = value.strip()
        return (value, None) if value in spec["choices"] else (None, "is not a valid option")
    if kind == "lines":
        seen = set()
        items = []
        for line in value.replace("\r", "\n").replace(",", "\n").split("\n"):
            label = " ".join(line.split())[: spec["max"]]
            if label and label.lower() not in seen:
                seen.add(label.lower())
                items.append(label)
        return "\n".join(items[: spec["max_items"]]) or _stored_default(spec), None
    if kind == "code":
        code = _CODE_RE.sub("", value.strip().upper())[: spec["max"]].strip("-")
        return code or _stored_default(spec), None
    if kind == "url":
        url = value.strip()
        if url and not (
            url.startswith("https://") or url.startswith("http://") or url.startswith(UPLOAD_URL_PREFIX)
        ):
            return None, "must start with https://"
        return url[:500], None
    if kind == "email":
        email = value.strip()[: spec["max"]]
        if email and not _EMAIL_RE.match(email):
            return None, "is not a valid email address"
        return email, None
    if kind == "multiline":
        text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        return text[: spec["max"]], None
    # text
    text = " ".join(value.split())[: spec["max"]]
    if not text and spec.get("required"):
        return _stored_default(spec), None
    return text, None


LABELS = {
    "currency_symbol": "Currency",
    "vat_rate": "VAT rate",
    "min_price_percent": "Salesman discount floor",
    "low_stock_threshold": "Low stock threshold",
    "credit_limit": "Credit limit",
    "brand_logo_url": "Logo",
    "company_email": "Company email",
    "quotation_valid_days": "Quotation validity",
}


def save_from_form(form):
    """Save the settings a form manages. Returns (changes, errors).

    A form lists the keys it owns in a hidden `settings_keys` field, so an
    unticked checkbox (which browsers do not send) is saved as "off" and
    keys from other sections are left alone. Forms without that field (older
    clients, tests) update only the keys they actually send.
    """
    managed = [k.strip() for k in form.get("settings_keys", "").split(",") if k.strip() in SETTINGS]
    if not managed:
        managed = [key for key in SETTINGS if key in form]
    with get_db() as conn:
        current = {
            row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings").fetchall()
        }
        changes = {}
        errors = []
        for key in managed:
            spec = SETTINGS[key]
            if key not in form:
                if spec["type"] != "bool":
                    continue
                raw = "off"
            else:
                raw = form.get(key)
            cleaned, error = _clean(key, spec, raw)
            if error:
                errors.append(f"{LABELS.get(key, key.replace('_', ' ').capitalize())} {error}.")
                continue
            old = current.get(key, _stored_default(spec))
            if cleaned != old:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, cleaned),
                )
                changes[key] = cleaned
        conn.commit()
    invalidate()
    return changes, errors

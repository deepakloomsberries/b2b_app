import csv
import hashlib
import io
import mimetypes
import secrets
import sqlite3
import json
import math
import os
import random
import re
import time
import urllib.request
from urllib.parse import quote, urlparse
from datetime import date, datetime, timedelta, timezone as _timezone

from dotenv import load_dotenv
from markupsafe import Markup, escape
from flask import (
    Flask,
    flash,
    redirect,
    Response,
    render_template,
    jsonify,
    request,
    send_file,
    session,
    url_for,
)
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    Image,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import check_password_hash, generate_password_hash
from openpyxl import load_workbook

from db import get_db, get_db_path, init_db, now_iso, set_setting
import app_settings as settings_registry
from app_settings import load_settings
import backups
import images
import google_sheets
import timeutil

load_dotenv()

_UTC = _timezone.utc

mimetypes.add_type("application/manifest+json", ".webmanifest")

app = Flask(__name__)


def secret_key_path():
    return os.path.join(os.path.dirname(os.path.abspath(get_db_path())), ".secret_key")


def stored_secret_key(path):
    """The key that signs login cookies, created once and kept in a private file.

    Without a fixed key every restart (and every extra worker process) would
    make its own, signing everybody out. Safe when several workers start at
    the same moment: the first one to create the file wins and the rest read it.
    """
    def read():
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError:
            return ""
        return value if len(value) >= 32 else ""

    existing = read()
    if existing:
        return existing
    key = secrets.token_hex(32)
    temp = f"{path}.{os.getpid()}.tmp"
    try:
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(key)
        try:
            os.link(temp, path)  # atomic, and fails if another worker was first
        except FileExistsError:
            existing = read()
            if existing:
                return existing
            os.replace(temp, path)  # an empty or damaged file: put a good key in
            temp = None
        except OSError:
            os.replace(temp, path)  # file systems without hard links
            temp = None
    except OSError as exc:
        print(
            f"[WARNING] Could not save the login key to {path} ({exc}). People will be signed out "
            "whenever the app restarts. Set FLASK_SECRET_KEY in your .env file.",
            flush=True,
        )
        return key
    finally:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass
    print(f"[SETUP] FLASK_SECRET_KEY not set; created {path} so sign-ins survive restarts.", flush=True)
    return key


app.secret_key = os.getenv("FLASK_SECRET_KEY") or stored_secret_key(secret_key_path())
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # catalogue files and pictures
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# The cookie is renewed by refresh_login() on page views only, so pictures
# and files are not each sent a new cookie.
app.config["SESSION_REFRESH_EACH_REQUEST"] = False
app.config["SESSION_PERMANENT"] = True
# The longest a login cookie is ever accepted. How long people actually stay
# signed in is the "login_days" setting, checked on every request.
MAX_LOGIN_DAYS = 90
DEFAULT_LOGIN_DAYS = 30
app.permanent_session_lifetime = timedelta(days=MAX_LOGIN_DAYS)



def request_is_https():
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return request.is_secure or forwarded == "https"


class _SessionInterface(SecureCookieSessionInterface):
    """Marks the login cookie Secure whenever the page was loaded over https
    (directly or behind the web server), without breaking plain-http local use."""

    def get_cookie_secure(self, app):  # noqa: ARG002
        return request_is_https()

    def get_expiration_time(self, app, session):  # noqa: ARG002
        """The browser keeps the cookie for the chosen number of days from now."""
        if not session.permanent:
            return None
        try:
            days = int(session.get("keep") or DEFAULT_LOGIN_DAYS)
        except (TypeError, ValueError):
            days = DEFAULT_LOGIN_DAYS
        return datetime.now(_UTC) + timedelta(days=max(1, min(days, MAX_LOGIN_DAYS)))


app.session_interface = _SessionInterface()

_db_initialized = False
_catalog_cache = {"timestamp": 0, "data": None, "version": None}
_CATALOG_CACHE_TTL = 120


def _seed_default_admin():
    """Create a default admin user on first run if none exists."""
    import secrets as _secrets
    with get_db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role = 'admin'"
        ).fetchone()[0]
        if count > 0:
            return
        username = os.getenv("ADMIN_USERNAME", "admin")
        password = os.getenv("ADMIN_PASSWORD", "")
        if not password:
            password = _secrets.token_urlsafe(12)
            print(
                f"[SETUP] No ADMIN_PASSWORD set. Generated admin password: {password}",
                flush=True,
            )
            print(
                "[SETUP] Set ADMIN_USERNAME and ADMIN_PASSWORD in your .env to use fixed credentials.",
                flush=True,
            )
        password_hash = generate_password_hash(password)
        conn.execute(
            "INSERT INTO users (name, role, password, created_at) VALUES (?, 'admin', ?, ?)",
            (username, password_hash, now_iso()),
        )
        conn.commit()
        print(f"[SETUP] Default admin user '{username}' created.", flush=True)


@app.before_request
def setup_database():
    global _db_initialized
    if not _db_initialized:
        init_db()
        _seed_default_admin()
        _db_initialized = True


def daily_housekeeping():
    """Runs once a day after the backup: clear out old, already-seen clutter."""
    cutoff = (datetime.utcnow() - timedelta(days=90)).isoformat()
    with get_db() as conn:
        conn.execute(
            "DELETE FROM notification_reads WHERE notification_id IN "
            "(SELECT id FROM notifications WHERE created_at < ?)",
            (cutoff,),
        )
        conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))
        conn.execute(
            "DELETE FROM login_attempts WHERE last_attempt_at < ?",
            ((datetime.utcnow() - timedelta(days=7)).isoformat(),),
        )
        conn.commit()
    try:
        images.prune(load_settings(refresh=True)["image_version"])
    except Exception as exc:  # noqa: BLE001
        print(f"[pictures] clean-up skipped: {exc}", flush=True)


@app.before_request
def daily_backup():
    if request.endpoint in {"static", "service_worker", "image_thumbnail"}:
        return None
    try:
        backups.ensure_daily_backup(local_now().strftime("%Y-%m-%d"), after=daily_housekeeping)
    except Exception as exc:  # noqa: BLE001 - a backup problem must never block the app
        print(f"[backup] could not start: {exc}", flush=True)
    return None


@app.before_request
def require_login():
    open_endpoints = {"login", "static", "service_worker"}
    if request.endpoint in open_endpoints or request.endpoint is None:
        return None
    if not session.get("user"):
        return redirect(url_for("login"))
    if request.endpoint == "image_thumbnail":
        return None  # pictures: being signed in is enough, keep them fast
    if not refresh_login():
        session.clear()
        flash("Please sign in again.", "info")
        return redirect(url_for("login"))
    return None


def login_days():
    try:
        return int(load_settings()["login_days"])
    except (KeyError, TypeError, ValueError):
        return DEFAULT_LOGIN_DAYS


def start_login(record):
    """Sign this device in and keep it signed in for the chosen number of days."""
    session.clear()
    session["user"] = session_user(record)
    session["seen"] = int(time.time())
    session["keep"] = login_days()
    session.permanent = True


def refresh_login():
    """True while this device's sign-in is still good; also extends it.

    The cookie is long-lived, so it is checked against the user record on
    every request: a deleted user or a changed password signs the device out,
    a role change applies at once, and a device that has not been used for
    longer than the "keep people signed in" setting has to sign in again.
    Each visit restarts that countdown.
    """
    user = session.get("user")
    if not user:
        return False
    with get_db() as conn:
        record = conn.execute(
            "SELECT id, name, role, password FROM users WHERE id = ?", (user.get("id"),)
        ).fetchone()
    if not record or (user.get("pw") and user["pw"] != password_stamp(record["password"])):
        return False
    keep = login_days()
    now = int(time.time())
    try:
        seen = int(session.get("seen") or now)
    except (TypeError, ValueError):
        seen = now
    if now - seen > keep * 86400:
        return False
    session["user"] = session_user(record)
    session["seen"] = now
    session["keep"] = keep
    session.permanent = True
    session.modified = True
    return True


def password_stamp(stored_password):
    """Short fingerprint of the stored password hash, kept in the session."""
    return hashlib.sha256((stored_password or "").encode("utf-8")).hexdigest()[:16]


def session_user(record):
    return {
        "id": record["id"],
        "name": record["name"],
        "role": normalize_user_role(record["role"]),
        "pw": password_stamp(record["password"]),
    }


CSRF_SESSION_KEY = "_csrf_token"


def get_csrf_token():
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


app.jinja_env.globals["csrf_token"] = get_csrf_token


@app.before_request
def skip_prefetch_with_messages():
    """A page opened ahead of a tap must not use up a message meant for the
    page the person is on; those requests are simply answered later."""
    if request.headers.get("X-Prefetch") and session.get("_flashes"):
        return "", 204
    return None


# ---- Pictures: phone-sized copies (see images.py) -------------------------------
def image_version():
    return load_settings()["image_version"]


def thumb(src, width=images.SMALL):
    """Address of the phone-sized copy of a picture, for templates."""
    if not src:
        return ""
    return images.thumb_url(str(src).strip(), width, image_version())


app.jinja_env.globals["thumb"] = thumb
app.jinja_env.globals["thumbs_on"] = images.enabled


def known_picture(src):
    """Only pictures the catalogue actually uses are copied (never any address)."""
    with get_db() as conn:
        return conn.execute(
            "SELECT 1 FROM products WHERE ? IN (image_url, image_url_1, image_url_2, image_url_3, image_url_4) "
            "UNION ALL SELECT 1 FROM categories WHERE image_url = ? "
            "UNION ALL SELECT 1 FROM subcategories WHERE image_url = ? "
            "UNION ALL SELECT 1 FROM sub_subcategories WHERE image_url = ? LIMIT 1",
            (src, src, src, src),
        ).fetchone() is not None


def picture_sources():
    """(small, large): pictures to prepare ahead. Small copies of every picture,
    card pictures first; large copies only of each product's main photo (the
    first one product details shows; the others are made when opened)."""
    def clean(values):
        seen, out = set(), []
        for value in values:
            value = (value or "").strip()
            if value and value not in seen:
                seen.add(value)
                out.append(value)
        return out

    with get_db() as conn:
        cards = [
            row[0] for row in conn.execute(
                "SELECT image_url FROM categories UNION ALL SELECT image_url FROM subcategories "
                "UNION ALL SELECT image_url FROM sub_subcategories"
            ).fetchall()
        ]
        product_rows = conn.execute(
            "SELECT image_url, image_url_1, image_url_2, image_url_3, image_url_4 FROM products "
            "ORDER BY is_active DESC, COALESCE(sort_order, 999999), title"
        ).fetchall()
    product_pictures, main_pictures = [], []
    for row in product_rows:
        ordered = [row["image_url_1"], row["image_url_2"], row["image_url_3"], row["image_url_4"], row["image_url"]]
        product_pictures.extend(ordered)
        main_pictures.extend([value for value in ordered if (value or "").strip()][:1])
    return clean(cards + product_pictures), clean(main_pictures)


@app.before_request
def prepare_pictures():
    if request.endpoint in {None, "static", "service_worker", "image_thumbnail", "login"}:
        return None
    if not session.get("user"):
        return None
    try:
        images.ensure_warmup(
            load_settings().get("catalog_version"),
            # Read fresh from the database when called from the background thread.
            lambda: load_settings()["image_version"],
            picture_sources,
            app.static_folder,
        )
    except Exception as exc:  # noqa: BLE001 - never block a page for this
        print(f"[pictures] could not start: {exc}", flush=True)
    return None


THUMB_CACHE_SECONDS = 30 * 86400


@app.route("/img/<int:width>")
def image_thumbnail(width):
    """The phone-sized copy of a catalogue picture.

    Ready copies are kept by the phone for 30 days. A picture without a copy
    yet is sent as the original (as before) while the copy is made.
    """
    src = (request.args.get("src") or "").strip()
    if width not in images.WIDTHS or not images.is_proxyable(src):
        return "", 404
    if not images.enabled():
        return redirect(src)
    version = image_version()
    if request.args.get("v") != str(version):
        response = redirect(images.thumb_url(src, width, version))
        response.headers["Cache-Control"] = "no-store"
        return response
    path = images.cache_path(src, width, version)
    if os.path.exists(path):
        images.touch(path)
        response = send_file(path, mimetype=images.MIMETYPE, conditional=True, max_age=THUMB_CACHE_SECONDS)
        response.headers["Cache-Control"] = f"private, max-age={THUMB_CACHE_SECONDS}"
        return response
    if not known_picture(src):
        return "", 404
    images.request_build(src, width, version, app.static_folder)
    response = redirect(src)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.before_request
def enforce_csrf():
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    expected = session.get(CSRF_SESSION_KEY)
    header_token = request.headers.get("X-CSRFToken")
    submitted = request.form.get("csrf_token") or header_token
    if not expected or not submitted or not secrets.compare_digest(submitted, expected):
        # fetch() follows redirects and lands on a 200, so a caller that
        # authenticates via the header (JS) must get a real error status -
        # otherwise `response.ok` looks like success for a request that
        # never went through.
        if header_token is not None:
            return jsonify({"error": "csrf_failed"}), 400
        flash("Your session expired. Please try again.", "error")
        return redirect(request.referrer or url_for("home"))
    return None


def require_admin():
    user = session.get("user")
    if not user or normalize_user_role(user.get("role")) != "admin":
        flash("Admin access required.", "error")
        return redirect(url_for("home"))
    return None


def order_scope(alias="o"):
    """Limit order queries to the signed-in salesman when the admin has chosen
    "Salesmen see only their own orders". Returns (sql, params); the sql is ""
    (no limit) for warehouse and admin users or when the setting is off."""
    user = session.get("user") or {}
    if (
        load_settings()["salesman_scope"] == "own"
        and normalize_user_role(user.get("role")) == "user"
    ):
        return f"COALESCE({alias}.submitted_by, '') = ?", [user.get("name", "")]
    return "", []


def scoped_to_self():
    return bool(order_scope()[0])


def can_see_order(submitted_by):
    sql, params = order_scope()
    return not sql or (submitted_by or "") == params[0]


def get_orders_view_param():
    view = (request.args.get("view") or request.form.get("view") or "").strip().lower()
    return view if view in {"live", "history"} else "history"


def parse_iso_date(value):
    if not value:
        return None
    try:
        cleaned = str(value).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1]
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return None


def parse_float(value, default=0.0):
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return default


def parse_int(value):
    if value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def normalize_user_role(role):
    normalized = str(role or "user").strip().lower()
    return normalized if normalized in {"user", "warehouse", "admin"} else "user"


MIN_PASSWORD_LENGTH = 6
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_MINUTES = 15


def check_login_lockout(conn, identifier):
    row = conn.execute(
        "SELECT locked_until FROM login_attempts WHERE identifier = ?", (identifier,)
    ).fetchone()
    if not row or not row["locked_until"]:
        return None
    locked_until = parse_iso_date(row["locked_until"])
    if locked_until and locked_until > datetime.utcnow():
        return locked_until
    return None


def register_failed_login(conn, identifier):
    row = conn.execute(
        "SELECT fail_count FROM login_attempts WHERE identifier = ?", (identifier,)
    ).fetchone()
    fail_count = (row["fail_count"] if row else 0) + 1
    locked_until = None
    if fail_count >= LOGIN_MAX_ATTEMPTS:
        locked_until = (
            datetime.utcnow() + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)
        ).isoformat()
        fail_count = 0
    conn.execute(
        "INSERT INTO login_attempts (identifier, fail_count, locked_until, last_attempt_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(identifier) DO UPDATE SET fail_count = excluded.fail_count, "
        "locked_until = excluded.locked_until, last_attempt_at = excluded.last_attempt_at",
        (identifier, fail_count, locked_until, now_iso()),
    )
    conn.commit()


def clear_login_attempts(conn, identifier):
    conn.execute("DELETE FROM login_attempts WHERE identifier = ?", (identifier,))
    conn.commit()


def require_warehouse():
    user = session.get("user")
    if not user or normalize_user_role(user.get("role")) not in {"warehouse", "admin"}:
        flash("Warehouse or admin access required.", "error")
        return redirect(url_for("orders_list"))
    return None


def sanitize_csv_cell(value):
    """Prefix a leading apostrophe on values that could be read as spreadsheet
    formulas (=, +, -, @) so downloaded/exported CSVs open safely in Excel/Sheets."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@"):
        return "'" + text
    return text


def get_salesman_price_overrides(conn, user_id):
    """Return {sku: price} of this salesman's custom prices, or {} if none."""
    if not user_id:
        return {}
    rows = conn.execute(
        "SELECT sku, price FROM salesman_prices WHERE user_id = ?", (user_id,)
    ).fetchall()
    return {row["sku"]: row["price"] for row in rows}


def resolve_product_base_price(sku, product_row, overrides):
    """Effective unit price for this salesman: their override if set, else the
    product's standard price (price, falling back to price_credit)."""
    if sku in overrides:
        return overrides[sku]
    return (
        product_row["price"]
        if product_row["price"] is not None
        else product_row["price_credit"]
    )


def get_min_price_percent():
    return load_settings()["min_price_percent"]


def get_vat_rate():
    """VAT rate as a decimal fraction (e.g. 0.15), from the vat_rate setting (percent)."""
    return load_settings()["vat_rate"] / 100.0


UPLOAD_IMAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "uploads", "images")
MAX_IMAGE_BYTES = 3 * 1024 * 1024
_IMAGE_SIGNATURES = {
    "jpg": (b"\xff\xd8\xff",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "gif": (b"GIF87a", b"GIF89a"),
}


def save_uploaded_image(upload, kind):
    """Store an uploaded picture under static/uploads/images.

    Only real JPEG/PNG/GIF/WebP files (checked by their first bytes, not just
    the name) up to 3 MB are accepted, saved under a random name.
    Returns (url, error).
    """
    if not upload or not upload.filename:
        return None, None
    data = upload.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return None, "Picture is too large (max 3 MB)."
    ext = None
    for candidate, signatures in _IMAGE_SIGNATURES.items():
        if any(data.startswith(sig) for sig in signatures):
            ext = candidate
            break
    if ext is None and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = "webp"
    if ext is None:
        return None, "Please upload a JPG, PNG, WebP or GIF picture."
    os.makedirs(UPLOAD_IMAGE_DIR, exist_ok=True)
    safe_kind = re.sub(r"[^a-z]", "", kind.lower()) or "image"
    filename = f"{safe_kind}-{secrets.token_hex(8)}.{ext}"
    with open(os.path.join(UPLOAD_IMAGE_DIR, filename), "wb") as handle:
        handle.write(data)
    return f"/static/uploads/images/{filename}", None


def static_url(filename):
    """URL for a static file with a cache-busting ?v=<mtime> query string, so
    browsers fetch new CSS/JS right after a deploy instead of serving a stale
    cached copy until the user does a hard refresh."""
    file_path = os.path.join(app.static_folder, filename)
    try:
        version = int(os.path.getmtime(file_path))
    except OSError:
        version = 0
    return url_for("static", filename=filename, v=version)


app.jinja_env.globals["static_url"] = static_url


def get_credit_warning(customer):
    """Return a warning dict if the customer's outstanding balance exceeds the
    configured credit limit, or None if the limit is disabled (0) or not exceeded."""
    credit_limit = load_settings()["credit_limit"]
    outstanding_balance = parse_float(customer["outstanding_balance"]) if customer else 0.0
    if credit_limit <= 0 or outstanding_balance <= credit_limit:
        return None
    return {
        "outstanding_balance": outstanding_balance,
        "credit_limit": credit_limit,
    }


def app_tz():
    """The business time zone (Admin > Settings); times are stored in UTC."""
    return timeutil.get_tz(load_settings()["timezone"])


def local_now():
    return timeutil.local_now(app_tz())


def to_local(value):
    """Stored UTC timestamp -> aware datetime in the business time zone."""
    return timeutil.to_local(value, app_tz())


def created_between(column, start_day, end_day):
    """SQL filter + params for rows created on local days start..end (inclusive)."""
    start_sql, end_sql = timeutil.utc_range(start_day, end_day, app_tz())
    ts = timeutil.SQL_TS.format(col=column)
    clauses, params = [], []
    if start_sql:
        clauses.append(f"{ts} >= ?")
        params.append(start_sql)
    if end_sql:
        clauses.append(f"{ts} < ?")
        params.append(end_sql)
    return clauses, params


def created_this_month(column):
    start_sql, end_sql = timeutil.month_range(app_tz())
    ts = timeutil.SQL_TS.format(col=column)
    return f"{ts} >= ? AND {ts} < ?", [start_sql, end_sql]


def format_datetime(value):
    if not value:
        return ""
    local = to_local(value)
    return local.strftime("%d %b %Y, %I:%M %p") if local else str(value)


def format_date(value):
    if not value:
        return ""
    local = to_local(value)
    return local.strftime("%d-%B-%Y") if local else str(value)


def has_recent_duplicate_order(conn, customer_id, submitter_name, valid_items, cutoff_iso):
    item_totals = {sku: qty for sku, qty, *_ in valid_items}
    if not item_totals:
        return None
    candidates = conn.execute(
        "SELECT id, order_number FROM orders "
        "WHERE customer_id = ? AND COALESCE(submitted_by, '') = ? AND created_at >= ? "
        "ORDER BY created_at DESC",
        (customer_id, submitter_name, cutoff_iso),
    ).fetchall()
    for candidate in candidates:
        candidate_items = conn.execute(
            "SELECT sku, qty FROM order_items WHERE order_id = ?",
            (candidate["id"],),
        ).fetchall()
        candidate_totals = {}
        for row in candidate_items:
            candidate_totals[row["sku"]] = candidate_totals.get(row["sku"], 0) + int(
                row["qty"] or 0
            )
        if candidate_totals == item_totals:
            return candidate["order_number"]
    return None


def timezone_options():
    """(name, 'Saudi Arabia (Riyadh) · UTC+3') pairs for the Settings select."""
    options = []
    for name, (label, _fallback) in timeutil.TIMEZONES.items():
        offset = timeutil.local_now(timeutil.get_tz(name)).utcoffset() or timedelta(0)
        minutes = int(offset.total_seconds() // 60)
        sign = "+" if minutes >= 0 else "-"
        hours, rest = divmod(abs(minutes), 60)
        text = f"UTC{sign}{hours}" + (f":{rest:02d}" if rest else "")
        options.append((name, label if name == "UTC" else f"{label} · {text}"))
    return options


def export_timestamp(value):
    """Order time for CSV exports: local, spreadsheet-friendly."""
    local = to_local(value)
    return local.strftime("%Y-%m-%d %H:%M") if local else (value or "")


def utc_iso_z(value):
    parsed = timeutil.parse_utc(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed else ""


app.add_template_filter(format_datetime, "format_dt")
app.add_template_filter(format_date, "format_date")


def format_money(value):
    """1234.5 -> '1,234.50' for display (thousands separators, 2 decimals)."""
    try:
        return f"{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def format_short_date(value):
    """ISO timestamp -> '03 Dec 2026'."""
    if not value:
        return ""
    local = to_local(value)
    return local.strftime("%d %b %Y") if local else str(value)


_CUSTOMER_CODE_RE = re.compile(r"^\s*([A-Za-z]{1,4}\d{2,8})\s*[-–:]\s*(.+)$")


def split_customer_code(name):
    """'C0220-Al Khalaf Trading' -> ('C0220', 'Al Khalaf Trading'). Names without
    a leading account code come back as ('', name)."""
    text = (name or "").strip()
    match = _CUSTOMER_CODE_RE.match(text)
    if match:
        return match.group(1), match.group(2).strip()
    return "", text


def name_initials(name):
    """Two-letter avatar initials, skipping a leading customer account code so
    every 'C0xxx-...' buyer doesn't end up with the same 'C' avatar."""
    _, display = split_customer_code(name)
    words = [word for word in re.split(r"[\s\-_/.,&()]+", display) if word and word[0].isalnum()]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def render_icon(name, cls=""):
    """Inline reference to a symbol in templates/_icons.html."""
    classes = "icon" + (f" {cls}" if cls else "")
    return Markup(
        f'<svg class="{escape(classes)}" aria-hidden="true" focusable="false">'
        f'<use href="#i-{escape(name)}"></use></svg>'
    )


def clean_product_title(title, sku=None):
    """'DT6297 DONETELLA | Fitted Sheet | King' -> 'DONETELLA · Fitted Sheet · King'.

    Drops a leading SKU (shown separately) and turns the catalogue's pipe
    separators into readable dots.
    """
    text = str(title or "").strip()
    sku_text = str(sku or "").strip()
    if sku_text and text.lower().startswith(sku_text.lower()):
        rest = text[len(sku_text):]
        if not rest or rest[0] in " -\u2013:|":
            text = rest.lstrip(" -\u2013:|")
    parts = [part.strip() for part in text.split("|") if part.strip()]
    return " \u00b7 ".join(parts) if parts else (text or sku_text)


def split_product_title(title, sku=None):
    """'DONETELLA | Fitted Sheet | King | Cream' -> brand, name and details.

    Mirrors parseTitle() in catalog.js so the cart reads like the catalog cards.
    """
    text = clean_product_title(title, sku)
    parts = [part.strip() for part in text.split("\u00b7") if part.strip()]
    if not parts:
        return {"brand": "", "name": text, "details": ""}
    first = parts[0]
    looks_like_brand = len(first) <= 24 and first.upper() == first and any(ch.isalpha() for ch in first)
    if len(parts) >= 2 and looks_like_brand:
        return {"brand": first, "name": parts[1], "details": " \u00b7 ".join(parts[2:])}
    return {"brand": "", "name": first, "details": " \u00b7 ".join(parts[1:])}


app.add_template_filter(format_money, "money")
app.add_template_filter(clean_product_title, "product_title")
app.jinja_env.globals["product_parts"] = split_product_title
app.add_template_filter(format_short_date, "short_date")
app.add_template_filter(name_initials, "initials")
app.jinja_env.globals["icon"] = render_icon
app.jinja_env.globals["split_customer_code"] = split_customer_code


BUILTIN_LOGO_BRAND = "donetella"
BUILTIN_LOGO_PNG = os.path.join(app.root_path, "static", "brand", "donetella-logo.png")


def uses_builtin_logo(settings):
    """The bundled Donetella logo stands in when no logo has been uploaded
    and the brand name is still Donetella."""
    return not settings["brand_logo_url"] and (
        (settings["brand_name"] or "").strip().lower() == BUILTIN_LOGO_BRAND
    )


@app.context_processor
def inject_app_settings():
    """Admin settings (and the brand name) for every template."""
    try:
        settings = load_settings()
    except sqlite3.Error:
        # e.g. the 500 page while the database is unavailable
        settings = settings_registry.AppSettings(
            {key: spec["default"] for key, spec in settings_registry.SETTINGS.items()}
        )
        settings["brand_name"] = settings_registry.default_brand_name()
        settings["buyer_group_options"] = [("default", "Default"), ("premium", "Premium")]
        settings["catalog_version"] = "0"
    return {
        "settings": settings,
        "brand_name": settings["brand_name"],
        "builtin_logo": uses_builtin_logo(settings),
    }


def log_audit(conn, action, entity, details=None):
    actor = session.get("user", {}).get("name", "Unknown")
    payload = json.dumps(details or {}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO audit_logs (actor, action, entity, details, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (actor, action, entity, payload, now_iso()),
    )


def get_active_notifications(conn, user_role, user_name, limit=20):
    return conn.execute(
        """
        SELECT n.id,
               n.title,
               n.message,
               n.priority,
               n.action_url,
               n.created_at,
               COALESCE(n.expires_at, '') AS expires_at,
               n.audience_role,
               CASE WHEN nr.id IS NULL THEN 0 ELSE 1 END AS is_read
        FROM notifications n
        LEFT JOIN notification_reads nr
            ON nr.notification_id = n.id
            AND nr.reader_name = ?
        WHERE (n.audience_role = 'all' OR n.audience_role = ?)
          AND (n.expires_at IS NULL OR n.expires_at = '' OR n.expires_at > ?)
        ORDER BY n.created_at DESC
        LIMIT ?
        """,
        (user_name, user_role, now_iso(), limit),
    ).fetchall()


def parse_datetime_local(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def create_notification(
    conn,
    title,
    message,
    audience_role="all",
    priority="info",
    action_url=None,
    expires_at=None,
):
    conn.execute(
        "INSERT INTO notifications (title, message, audience_role, priority, action_url, expires_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            title,
            message,
            audience_role,
            priority,
            action_url,
            expires_at,
            now_iso(),
        ),
    )


def load_catalog_rows(file_storage):
    filename = (file_storage.filename or "").lower()
    ext = os.path.splitext(filename)[1]
    raw_bytes = file_storage.read()
    if ext in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        workbook = load_workbook(io.BytesIO(raw_bytes), data_only=True)
        sheet = workbook.active
        rows = list(sheet.iter_rows(values_only=True))
        if not rows:
            return None, "The uploaded Excel file is empty."
        headers = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
        data_rows = []
        for row in rows[1:]:
            row_dict = {}
            for header, cell in zip(headers, row):
                if header:
                    row_dict[header] = "" if cell is None else str(cell)
            if any(value for value in row_dict.values()):
                data_rows.append(row_dict)
        return data_rows, None
    if ext == ".csv":
        try:
            decoded = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = raw_bytes.decode("latin-1", errors="replace")
        reader = csv.DictReader(decoded.splitlines())
        return list(reader), None
    return None, "Please upload a CSV or Excel (.xlsx) file."


def sync_reserved_stock(conn):
    for attempt in range(3):
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM reserved_stock")
            conn.execute(
                "INSERT INTO reserved_stock (sku, reserved_qty) "
                "SELECT oi.sku, SUM(oi.qty) "
                "FROM order_items oi "
                "JOIN orders o ON o.id = oi.order_id "
                "WHERE o.order_status IN ('submitted', 'accepted', 'packed', 'shipped') "
                "GROUP BY oi.sku"
            )
            conn.commit()
            return
        except sqlite3.OperationalError as error:
            conn.rollback()
            if "locked" not in str(error).lower() or attempt == 2:
                raise
            time.sleep(0.2 * (attempt + 1))


def ensure_reserved_stock(conn):
    existing = conn.execute(
        "SELECT 1 FROM reserved_stock LIMIT 1"
    ).fetchone()
    if existing is None:
        sync_reserved_stock(conn)


def adjust_reserved_stock(conn, order_id, multiplier):
    items = conn.execute(
        "SELECT sku, qty FROM order_items WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    for item in items:
        conn.execute(
            "INSERT INTO reserved_stock (sku, reserved_qty) VALUES (?, ?) "
            "ON CONFLICT(sku) DO UPDATE SET reserved_qty = MAX(reserved_qty + ?, 0)",
            (item["sku"], item["qty"] * multiplier, item["qty"] * multiplier),
        )


def verify_password(conn, user, password):
    stored = user["password"]
    if stored.startswith("pbkdf2:") or stored.startswith("scrypt:"):
        return check_password_hash(stored, password)
    if stored == password:
        conn.execute(
            "UPDATE users SET password = ? WHERE id = ?",
            (generate_password_hash(password), user["id"]),
        )
        conn.commit()
        return True
    return False


def user_email_exists(email):
    with get_db() as conn:
        return (
            conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
            is not None
        )


def generate_order_number(conn):
    date_part = local_now().strftime("%Y%m%d")
    prefix = load_settings()["order_number_prefix"] or "ORD"
    while True:
        suffix = f"{random.randint(0, 9999):04d}"
        order_number = f"{prefix}-{date_part}-{suffix}"
        existing = conn.execute(
            "SELECT 1 FROM orders WHERE order_number = ?", (order_number,)
        ).fetchone()
        if not existing:
            return order_number


def invalidate_catalog_cache():
    """Call after anything that changes the catalogue. Bumps a version stored
    in the database, so every web worker (not just this one) rebuilds."""
    _catalog_cache["timestamp"] = 0
    _catalog_cache["data"] = None
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('catalog_version', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    settings_registry.invalidate()


def get_cached_catalog_data():
    now = time.time()
    version = load_settings()["catalog_version"]
    cached = _catalog_cache.get("data")
    if (
        cached
        and _catalog_cache.get("version") == version
        and now - _catalog_cache["timestamp"] < _CATALOG_CACHE_TTL
    ):
        return cached

    reservation_mode = load_settings()["reservation_mode"]
    with get_db() as conn:
        if reservation_mode:
            ensure_reserved_stock(conn)
        avail_expr = (
            "COALESCE(s.stock_qty, 0) - COALESCE(r.reserved_qty, 0)"
            if reservation_mode
            else "COALESCE(s.stock_qty, 0)"
        )
        products = conn.execute(
            "SELECT p.*, "
            "COALESCE(s.stock_qty, 0) AS stock_qty, "
            "COALESCE(r.reserved_qty, 0) AS reserved_qty, "
            f"{avail_expr} AS available_qty "
            "FROM products p "
            "LEFT JOIN stock s ON p.sku = s.sku "
            "LEFT JOIN reserved_stock r ON p.sku = r.sku "
            "WHERE p.is_active = 1 "
            "ORDER BY COALESCE(p.sort_order, 999999), p.title"
        ).fetchall()
        category_rows = conn.execute(
            "SELECT name, image_url FROM categories ORDER BY name"
        ).fetchall()
        subcategory_rows = conn.execute(
            "SELECT name, category_name, image_url FROM subcategories ORDER BY name"
        ).fetchall()
        sub_subcategory_rows = conn.execute(
            "SELECT name, subcategory_name, image_url FROM sub_subcategories ORDER BY name"
        ).fetchall()

    categories = sorted({p["category"] for p in products if p["category"]})
    subcategories = sorted({p["subcategory"] for p in products if p["subcategory"]})
    category_images = {row["name"]: row["image_url"] for row in category_rows}
    subcategory_images = {row["name"]: row["image_url"] for row in subcategory_rows}
    sub_subcategory_images = {
        row["name"]: row["image_url"] for row in sub_subcategory_rows
    }

    # Build hierarchy from active products so stale/unmapped taxonomy rows
    # do not appear in the catalog filters.
    subcategory_map = {}
    sub_subcategory_map = {}
    # First product photo (in catalogue order) for each subcategory and each
    # subcategory/type pair: shown when no picture was uploaded for them.
    subcategory_photos = {}
    type_photos = {}
    for product in products:
        category_name = product["category"] or ""
        subcategory_name = product["subcategory"] or ""
        sub_subcategory_name = product["sub_subcategory"] or ""

        if subcategory_name:
            subcategory_map.setdefault(category_name, set()).add(subcategory_name)
        if sub_subcategory_name:
            sub_subcategory_map.setdefault(subcategory_name, set()).add(
                sub_subcategory_name
            )
        photo = (
            product["image_url"]
            or product["image_url_1"]
            or product["image_url_2"]
            or product["image_url_3"]
            or product["image_url_4"]
        )
        if photo and subcategory_name:
            subcategory_photos.setdefault(f"{category_name}||{subcategory_name}", photo)
            if sub_subcategory_name:
                type_photos.setdefault(f"{subcategory_name}||{sub_subcategory_name}", photo)

    data = {
        "products": products,
        "categories": categories,
        "subcategories": subcategories,
        "category_images": category_images,
        "subcategory_map": subcategory_map,
        "subcategory_images": subcategory_images,
        "sub_subcategory_map": sub_subcategory_map,
        "sub_subcategory_images": sub_subcategory_images,
        "subcategory_photos": subcategory_photos,
        "type_photos": type_photos,
    }
    _catalog_cache["timestamp"] = now
    _catalog_cache["data"] = data
    _catalog_cache["version"] = version
    return data


@app.route("/")
def home():
    if not session.get("user"):
        return redirect(url_for("login"))
    with get_db() as conn:
        total_buyers = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        draft_orders = conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0]
        month_sql, month_params = created_this_month("o.created_at")
        month_sql = f"{month_sql} AND {_NOT_CANCELLED}"
        scope_sql, scope_params = order_scope("o")
        if scope_sql:
            month_sql = f"{month_sql} AND {scope_sql}"
            month_params = [*month_params, *scope_params]
        orders_this_month = conn.execute(
            f"SELECT COUNT(*) FROM orders o WHERE {month_sql}",
            month_params,
        ).fetchone()[0]
        revenue_row = conn.execute(
            "SELECT SUM(oi.price_snapshot * oi.qty) AS total_revenue "
            "FROM orders o JOIN order_items oi ON o.id = oi.order_id "
            f"WHERE {month_sql}",
            month_params,
        ).fetchone()
        revenue_this_month = revenue_row["total_revenue"] or 0

        recent_activity = []
        orders = conn.execute(
            "SELECT o.id, o.order_number, o.created_at, o.customer_id, c.name AS customer_name "
            "FROM orders o JOIN customers c ON o.customer_id = c.id "
            f"{('WHERE ' + scope_sql) if scope_sql else ''} "
            "ORDER BY o.created_at DESC LIMIT 5",
            scope_params,
        ).fetchall()
        customers_recent = conn.execute(
            "SELECT id, name, created_at FROM customers ORDER BY created_at DESC LIMIT 5"
        ).fetchall()
        for row in orders:
            recent_activity.append(
                {
                    "timestamp": row["created_at"],
                    "action": "Order placed",
                    "reference": row["order_number"],
                    "detail": row["customer_name"],
                    "link": url_for("customer_detail", customer_id=row["customer_id"]),
                }
            )
        for row in customers_recent:
            recent_activity.append(
                {
                    "timestamp": row["created_at"],
                    "action": "Buyer created",
                    "reference": row["name"],
                    "detail": "",
                    "link": url_for("customer_detail", customer_id=row["id"]),
                }
            )
        recent_activity.sort(
            key=lambda item: item["timestamp"] or "", reverse=True
        )
        recent_activity = recent_activity[:5]

        beat_plan = conn.execute(
            "SELECT * FROM customers ORDER BY "
            "CASE priority_flag "
            "WHEN 'needs_visit' THEN 1 "
            "WHEN 'high_potential' THEN 2 "
            "WHEN 'on_hold' THEN 3 "
            "ELSE 4 END, "
            "CASE "
            "WHEN NULLIF(latitude, '') IS NULL OR NULLIF(longitude, '') IS NULL THEN 1 "
            "ELSE 0 END, "
            "CAST(NULLIF(latitude, '') AS REAL) ASC, "
            "CAST(NULLIF(longitude, '') AS REAL) ASC, "
            "COALESCE(last_visited_at, '') ASC "
            "LIMIT 5"
        ).fetchall()

    return render_template(
        "home_select_customer.html",
        own_numbers=scoped_to_self(),
        total_buyers=total_buyers,
        draft_orders=draft_orders,
        orders_this_month=orders_this_month,
        revenue_this_month=revenue_this_month,
        recent_activity=recent_activity,
        beat_plan=beat_plan,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    # Opening the sign-in address while still signed in (an old bookmark or
    # home-screen icon often points here) goes straight into the app.
    if request.method == "GET" and session.get("user"):
        if refresh_login():
            return redirect(url_for("home"))
        session.clear()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        normalized_username = username.lower()
        with get_db() as conn:
            user = conn.execute(
                "SELECT * FROM users WHERE LOWER(name) = ? OR LOWER(email) = ?",
                (normalized_username, normalized_username),
            ).fetchone()
            # Key the lockout on the resolved account name (not the typed
            # string) so alternating between a username and email for the
            # same account shares one attempt counter instead of doubling it.
            identifier = user["name"].lower() if user else normalized_username
            locked_until = check_login_lockout(conn, identifier)
            if locked_until:
                flash(
                    "Too many failed attempts. Try again after "
                    f"{to_local(locked_until).strftime('%I:%M %p').lstrip('0')}.",
                    "error",
                )
                return render_template("login.html")
            if user and verify_password(conn, user, password):
                clear_login_attempts(conn, identifier)
                # Re-read: verify_password may have upgraded a legacy password.
                user = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
                start_login(user)
                return redirect(url_for("home"))
            register_failed_login(conn, identifier)
        flash("Invalid credentials.", "error")
    return render_template("login.html")


@app.route("/account", methods=["GET", "POST"])
def account():
    """The signed-in person's own page: details and change password."""
    user_id = session["user"]["id"]
    with get_db() as conn:
        record = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if request.method == "POST":
            current = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "").strip()
            confirm = request.form.get("confirm_password", "").strip()
            if not verify_password(conn, record, current.strip()):
                flash("Your current password is not right.", "error")
            elif len(new_password) < MIN_PASSWORD_LENGTH:
                flash(f"The new password must be at least {MIN_PASSWORD_LENGTH} characters.", "error")
            elif new_password != confirm:
                flash("The two new passwords do not match.", "error")
            elif new_password == current.strip():
                flash("Choose a password different from the current one.", "error")
            else:
                new_hash = generate_password_hash(new_password)
                conn.execute("UPDATE users SET password = ? WHERE id = ?", (new_hash, user_id))
                log_audit(conn, "password_changed", "users", {"user_id": user_id})
                conn.commit()
                # Stay signed in here; every other device has to sign in again.
                session["user"]["pw"] = password_stamp(new_hash)
                session.modified = True
                flash("Password changed. Other devices have been signed out.", "success")
            return redirect(url_for("account"))
        month_sql, month_params = created_this_month("o.created_at")
        mine = conn.execute(
            "SELECT COUNT(DISTINCT o.id) AS orders, COALESCE(SUM(oi.qty * oi.price_snapshot), 0) AS revenue "
            "FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
            f"WHERE o.submitted_by = ? AND {month_sql} AND {_NOT_CANCELLED}",
            (record["name"], *month_params),
        ).fetchone()
    return render_template(
        "account.html",
        account=record,
        my_orders=mine["orders"] or 0,
        my_revenue=mine["revenue"] or 0,
        min_password_length=MIN_PASSWORD_LENGTH,
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/service-worker.js")
def service_worker():
    return send_file(
        os.path.join(app.root_path, "static", "js", "service-worker.js"),
        mimetype="application/javascript",
        max_age=0,
    )


@app.route("/notifications")
def notifications_feed():
    user = session.get("user")
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    with get_db() as conn:
        notifications = get_active_notifications(
            conn,
            normalize_user_role(user.get("role", "user")),
            user.get("name", "Unknown"),
        )
    payload = [
        {
            "id": row["id"],
            "title": row["title"],
            "message": row["message"],
            "priority": row["priority"],
            "action_url": row["action_url"],
            # "Z" tells the browser these are UTC, so "5 min ago" is right in
            # every time zone.
            "created_at": utc_iso_z(row["created_at"]),
            "expires_at": utc_iso_z(row["expires_at"]),
            "audience_role": row["audience_role"],
            "is_read": bool(row["is_read"]),
        }
        for row in notifications
    ]
    return jsonify({"notifications": payload})


@app.route("/notifications/read", methods=["POST"])
def mark_notification_read():
    user = session.get("user")
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or request.form
    notification_id = str(data.get("notification_id", "")).strip()
    if not notification_id.isdigit():
        return jsonify({"error": "Invalid notification id"}), 400
    with get_db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO notification_reads (notification_id, reader_name, read_at) "
            "VALUES (?, ?, ?)",
            (notification_id, user.get("name", "Unknown"), now_iso()),
        )
        conn.commit()
    return jsonify({"status": "ok"})


@app.route("/notifications/read-all", methods=["POST"])
def mark_all_notifications_read():
    user = session.get("user")
    with get_db() as conn:
        rows = get_active_notifications(
            conn,
            normalize_user_role(user.get("role", "user")),
            user.get("name", "Unknown"),
            limit=500,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO notification_reads (notification_id, reader_name, read_at) "
            "VALUES (?, ?, ?)",
            [(row["id"], user.get("name", "Unknown"), now_iso()) for row in rows if not row["is_read"]],
        )
        conn.commit()
    return jsonify({"status": "ok"})


@app.route("/customers")
def customers_list():
    query = request.args.get("q", "").strip()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT c.*, lo.created_at AS last_order_date, "
            "COALESCE(t.total, 0) AS last_order_total "
            "FROM customers c "
            "LEFT JOIN ("
            "  SELECT customer_id, id, created_at, "
            "         ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY created_at DESC) AS rn "
            "  FROM orders"
            ") lo ON lo.customer_id = c.id AND lo.rn = 1 "
            "LEFT JOIN ("
            "  SELECT order_id, SUM(qty * price_snapshot) AS total "
            "  FROM order_items GROUP BY order_id"
            ") t ON t.order_id = lo.id "
            "ORDER BY c.name"
        ).fetchall()
    credit_limit = load_settings()["credit_limit"]
    enriched_customers = []
    for row in rows:
        customer = dict(row)
        customer["over_credit_limit"] = (
            credit_limit > 0 and parse_float(customer["outstanding_balance"]) > credit_limit
        )
        enriched_customers.append(customer)
    return render_template(
        "customers_list.html", customers=enriched_customers, query=query
    )


@app.route("/customers/new", methods=["GET", "POST"])
def customer_new():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        address = request.form.get("address", "").strip()
        phone_code = request.form.get("phone_code", "").strip()
        email = request.form.get("email", "").strip()
        longitude = request.form.get("longitude", "").strip()
        latitude = request.form.get("latitude", "").strip()
        city = request.form.get("city", "").strip()
        state = request.form.get("state", "").strip()
        country = request.form.get("country", "").strip()
        zip_code = request.form.get("zip_code", "").strip()
        buyer_group = request.form.get("buyer_group", "").strip()
        app_user = 1 if request.form.get("app_user") else 0
        priority_flag = request.form.get("priority_flag", "").strip()
        outstanding_balance = parse_float(request.form.get("outstanding_balance"))
        if not name:
            flash("Customer name is required.", "error")
            return render_template("customer_new.html")
        with get_db() as conn:
            conn.execute(
                "INSERT INTO customers "
                "(name, phone, address, created_at, last_visited_at, phone_code, email, longitude, latitude, "
                "city, state, country, zip_code, buyer_group, app_user, priority_flag, outstanding_balance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    phone,
                    address,
                    now_iso(),
                    None,
                    phone_code,
                    email,
                    longitude,
                    latitude,
                    city,
                    state,
                    country,
                    zip_code,
                    buyer_group,
                    app_user,
                    priority_flag,
                    outstanding_balance,
                ),
            )
            new_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
        flash("Buyer added.", "success")
        return redirect(url_for("customer_detail", customer_id=new_id))
    return render_template("customer_new.html")


def whatsapp_number(customer):
    """Digits for a wa.me link: country code + number without its leading 0."""
    code = re.sub(r"\D", "", str(customer["phone_code"] or ""))
    phone = re.sub(r"\D", "", str(customer["phone"] or ""))
    if not phone:
        return ""
    if code and phone.startswith(code) and len(phone) > len(code) + 6:
        return phone
    return code + phone.lstrip("0")


def maps_url(customer):
    latitude = str(customer["latitude"] or "").strip()
    longitude = str(customer["longitude"] or "").strip()
    if latitude and longitude:
        query = f"{latitude},{longitude}"
    else:
        query = ", ".join(
            part.strip()
            for part in (customer["address"], customer["city"], customer["country"])
            if part and part.strip()
        )
    return f"https://www.google.com/maps/search/?api=1&query={quote(query)}" if query else ""


app.jinja_env.globals["whatsapp_number"] = whatsapp_number
app.jinja_env.globals["maps_url"] = maps_url

_NOT_CANCELLED = "COALESCE(o.order_status, 'submitted') != 'cancelled'"
_PRODUCT_IMAGE = "COALESCE(p.image_url, p.image_url_1, p.image_url_2, p.image_url_3, p.image_url_4)"


@app.route("/customers/<int:customer_id>")
def customer_detail(customer_id):
    """One buyer: contact, balance, order history and what they usually buy."""
    with get_db() as conn:
        customer = conn.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if not customer:
            flash("Buyer not found.", "error")
            return redirect(url_for("customers_list"))
        scope_sql, scope_params = order_scope("o")
        scope_and = f"AND {scope_sql}" if scope_sql else ""
        orders = conn.execute(
            "SELECT o.order_number, o.created_at, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(o.submitted_by, '') AS submitted_by, "
            "COALESCE(SUM(oi.price_snapshot * oi.qty), 0) AS total_amount, "
            "COALESCE(SUM(oi.qty), 0) AS total_qty "
            "FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
            f"WHERE o.customer_id = ? {scope_and} GROUP BY o.id ORDER BY o.created_at DESC LIMIT 30",
            (customer_id, *scope_params),
        ).fetchall()
        totals = conn.execute(
            "SELECT COUNT(DISTINCT o.id) AS orders, "
            "COALESCE(SUM(oi.price_snapshot * oi.qty), 0) AS revenue "
            "FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
            f"WHERE o.customer_id = ? AND {_NOT_CANCELLED} {scope_and}",
            (customer_id, *scope_params),
        ).fetchone()
        top_items = conn.execute(
            "SELECT oi.sku, MAX(oi.title_snapshot) AS title, SUM(oi.qty) AS qty, "
            "COUNT(DISTINCT o.id) AS times, MAX(o.created_at) AS last_ordered, "
            f"{_PRODUCT_IMAGE} AS image_url, p.is_active AS is_active "
            "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
            "LEFT JOIN products p ON p.sku = oi.sku "
            f"WHERE o.customer_id = ? AND {_NOT_CANCELLED} {scope_and} "
            "GROUP BY oi.sku ORDER BY times DESC, qty DESC LIMIT 8",
            (customer_id, *scope_params),
        ).fetchall()
        draft = conn.execute(
            "SELECT id, items_json, updated_at FROM drafts WHERE customer_id = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
            (customer_id,),
        ).fetchone()
    draft_units = 0
    if draft:
        try:
            draft_units = sum(
                parse_int(item.get("qty")) or 0
                for item in json.loads(draft["items_json"])
                if isinstance(item, dict)
            )
        except (json.JSONDecodeError, TypeError):
            draft_units = 0
    last_order = next((order for order in orders if order["order_status"] != "cancelled"), None)
    return render_template(
        "customer_detail.html",
        customer=customer,
        credit_warning=get_credit_warning(customer),
        own_numbers=bool(scope_sql),
        orders=orders,
        order_count=totals["orders"] or 0,
        lifetime_revenue=totals["revenue"] or 0,
        last_order=last_order,
        top_items=top_items,
        draft=draft if draft_units else None,
        draft_units=draft_units,
    )


@app.route("/customers/<int:customer_id>/visit", methods=["POST"])
def customer_visit(customer_id):
    with get_db() as conn:
        conn.execute(
            "UPDATE customers SET last_visited_at = ? WHERE id = ?",
            (now_iso(), customer_id),
        )
        conn.commit()
    flash("Marked as visited today.", "success")
    return redirect(request.referrer or url_for("customers_list"))


@app.route("/customers/<int:customer_id>/priority", methods=["POST"])
def update_customer_priority(customer_id):
    priority_flag = request.form.get("priority_flag", "").strip()
    outstanding_balance = parse_float(request.form.get("outstanding_balance"))
    with get_db() as conn:
        conn.execute(
            "UPDATE customers SET priority_flag = ?, outstanding_balance = ? WHERE id = ?",
            (priority_flag or None, outstanding_balance, customer_id),
        )
        conn.commit()
    flash("Buyer updated.", "success")
    return redirect(request.referrer or url_for("customers_list"))


@app.route("/catalog/<int:customer_id>")
def catalog(customer_id):
    draft_id = request.args.get("draft_id")
    view_setting = load_settings()["product_view"]
    with get_db() as conn:
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (customer_id,)
        ).fetchone()
        if not customer:
            flash("Customer not found.", "error")
            return redirect(url_for("home"))
        last_order = conn.execute(
            "SELECT id, created_at FROM orders WHERE customer_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (customer_id,),
        ).fetchone()
        last_order_total = 0
        if last_order:
            last_order_total = (
                conn.execute(
                    "SELECT COALESCE(SUM(qty * price_snapshot), 0) AS total "
                    "FROM order_items WHERE order_id = ?",
                    (last_order["id"],),
                ).fetchone()["total"]
                or 0
            )
        # What this buyer has ordered before (sku -> number of orders), for the
        # "Ordered before" shortcut and the hint on product cards.
        ordered_counts = {
            row["sku"]: row["times"]
            for row in conn.execute(
                "SELECT oi.sku, COUNT(DISTINCT o.id) AS times "
                "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
                f"WHERE o.customer_id = ? AND {_NOT_CANCELLED} GROUP BY oi.sku",
                (customer_id,),
            ).fetchall()
        }
        ensure_reserved_stock(conn)
        cached = get_cached_catalog_data()
        products = cached["products"]
        categories = cached["categories"]
        subcategories = cached["subcategories"]
        category_images = cached["category_images"]
        subcategory_map = cached["subcategory_map"]
        subcategory_images = cached["subcategory_images"]
        sub_subcategory_map = cached["sub_subcategory_map"]
        sub_subcategory_images = cached["sub_subcategory_images"]
        cfg = load_settings()
        # Picture for each subcategory / type card: the uploaded one, else
        # (if the admin allows it) a photo of one of its products.
        fallback = cfg["photo_fallback"]
        sub_card_images = {}
        for category, subs in subcategory_map.items():
            for sub in subs:
                key = f"{category}||{sub}"
                sub_card_images[key] = subcategory_images.get(sub) or (
                    cached["subcategory_photos"].get(key) if fallback != "off" else None
                )
        type_card_images = {}
        for sub, subsubs in sub_subcategory_map.items():
            for sub_sub in subsubs:
                key = f"{sub}||{sub_sub}"
                type_card_images[key] = sub_subcategory_images.get(sub_sub) or (
                    cached["type_photos"].get(key) if fallback == "all" else None
                )

        # Photo cards or compact name chips, per level ("auto" = cards only
        # where at least one option has a picture, so no rows of letter tiles).
        def wants_cards(display, has_photo):
            return display == "cards" or (display == "auto" and has_photo)

        card_subcategory_parents = {
            category
            for category, subs in subcategory_map.items()
            if wants_cards(cfg["subcategory_display"], any(sub_card_images.get(f"{category}||{s}") for s in subs))
        }
        card_type_parents = {
            sub
            for sub, subsubs in sub_subcategory_map.items()
            if wants_cards(cfg["type_display"], any(type_card_images.get(f"{sub}||{t}") for t in subsubs))
        }
        salesman_id = session.get("user", {}).get("id")
        price_overrides = get_salesman_price_overrides(conn, salesman_id)
        products_json = []
        for product in products:
            product_data = dict(product)
            sku = product_data.get("sku")
            price = product_data.get("price")
            price_credit = product_data.get("price_credit")
            price_cash = product_data.get("price_cash")
            override_price = price_overrides.get(sku)
            has_override = override_price is not None
            if has_override:
                price = override_price
                price_credit = override_price
                if price_cash is not None and price_cash > override_price:
                    price_cash = override_price
            products_json.append(
                {
                    "sku": sku,
                    "title": product_data.get("title"),
                    "category": product_data.get("category"),
                    "subcategory": product_data.get("subcategory"),
                    "sub_subcategory": product_data.get("sub_subcategory"),
                    "image_url_1": product_data.get("image_url_1"),
                    "image_url_2": product_data.get("image_url_2"),
                    "image_url_3": product_data.get("image_url_3"),
                    "image_url_4": product_data.get("image_url_4"),
                    "image_url": product_data.get("image_url"),
                    "price": price,
                    "price_cash": price_cash,
                    "price_credit": price_credit,
                    "has_override": has_override,
                    "reserved_qty": product_data.get("reserved_qty"),
                    "available_qty": product_data.get("available_qty"),
                    "stock_qty": product_data.get("stock_qty"),
                    "mfr_no": product_data.get("mfr_no"),
                    "sort_order": product_data.get("sort_order"),
                }
            )
    draft = None
    with get_db() as conn:
        if draft_id:
            draft = conn.execute(
                "SELECT * FROM drafts WHERE id = ? AND customer_id = ?",
                (draft_id, customer_id),
            ).fetchone()
        if not draft:
            draft = conn.execute(
                "SELECT * FROM drafts WHERE customer_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
                (customer_id,),
            ).fetchone()

    active_skus = {product["sku"] for product in products}
    catalog_settings = {
        "show_stock": load_settings()["show_stock_to_customers"],
        "low_stock_threshold": load_settings()["low_stock_threshold"],
        "currency_symbol": load_settings()["currency_symbol"],
        "show_sku": load_settings()["show_sku"],
        "show_mfr": load_settings()["show_mfr"],
        "show_cash_price": load_settings()["show_cash_price"],
        "show_ordered_before": load_settings()["show_ordered_before"],
    }
    return render_template(
        "catalog.html",
        customer=customer,
        credit_warning=get_credit_warning(customer),
        products=products,
        categories=categories,
        subcategories=subcategories,
        category_images=category_images,
        subcategory_map=subcategory_map,
        subcategory_images=subcategory_images,
        sub_subcategory_map=sub_subcategory_map,
        sub_subcategory_images=sub_subcategory_images,
        ordered_counts={
            sku: times for sku, times in ordered_counts.items() if sku in active_skus
        },
        card_subcategory_parents=card_subcategory_parents,
        card_type_parents=card_type_parents,
        sub_card_images=sub_card_images,
        type_card_images=type_card_images,
        products_json=products_json,
        view_setting=view_setting,
        draft=draft,
        last_order_date=last_order["created_at"] if last_order else None,
        last_order_total=last_order_total,
        catalog_settings=catalog_settings,
    )




@app.route("/catalog/<int:customer_id>/resume", methods=["POST"])
def catalog_resume(customer_id):
    items_json = request.form.get("items_json", "[]")
    try:
        items = json.loads(items_json)
    except json.JSONDecodeError:
        items = []
    if not isinstance(items, list):
        items = []
    items = [
        item for item in items
        if isinstance(item, dict) and (parse_int(item.get("qty")) or 0) > 0
    ]

    if not items:
        # Everything was removed on the review screen: drop the draft instead
        # of keeping an empty one in the Drafts list.
        with get_db() as conn:
            conn.execute("DELETE FROM drafts WHERE customer_id = ?", (customer_id,))
            conn.commit()
        return redirect(url_for("catalog", customer_id=customer_id))

    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM drafts WHERE customer_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
            (customer_id,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE drafts SET items_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(items), now_iso(), existing["id"]),
            )
            draft_id = existing["id"]
        else:
            conn.execute(
                "INSERT INTO drafts (customer_id, items_json, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (customer_id, json.dumps(items), now_iso(), now_iso()),
            )
            draft_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

    return redirect(url_for("catalog", customer_id=customer_id, draft_id=draft_id))


@app.route("/place_order", methods=["POST"])
def place_order():
    customer_id = request.form.get("customer_id")
    items_json = request.form.get("items_json", "[]")
    order_remarks = request.form.get("order_remarks", "").strip()
    try:
        items = json.loads(items_json)
    except json.JSONDecodeError:
        items = []

    if not customer_id or not items:
        flash("No items to place.", "error")
        return redirect(url_for("home"))

    submitter_name = session.get("user", {}).get("name", "Unknown")
    salesman_id = session.get("user", {}).get("id")
    min_price_percent = get_min_price_percent()

    reservation_on = load_settings()["reservation_mode"]
    allow_oversell = load_settings()["allow_oversell"]
    with get_db() as conn:
        # Take the write lock before checking stock, so two salesmen ordering
        # the last units at the same moment cannot both pass the check.
        conn.execute("BEGIN IMMEDIATE")
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (customer_id,)
        ).fetchone()
        if not customer:
            flash("Customer not found.", "error")
            return redirect(url_for("home"))

        avail_expr = (
            "COALESCE(s.stock_qty, 0) - COALESCE(r.reserved_qty, 0)"
            if reservation_on
            else "COALESCE(s.stock_qty, 0)"
        )
        price_overrides = get_salesman_price_overrides(conn, salesman_id)
        insufficient = []
        price_violations = []
        valid_items = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            sku = item.get("sku")
            qty = parse_int(item.get("qty")) or 0
            if qty <= 0 or not sku:
                continue
            row = conn.execute(
                "SELECT p.title, p.price, p.price_credit, p.price_cash, "
                f"{avail_expr} AS available_qty "
                "FROM products p "
                "LEFT JOIN stock s ON p.sku = s.sku "
                "LEFT JOIN reserved_stock r ON p.sku = r.sku "
                "WHERE p.sku = ?",
                (sku,),
            ).fetchone()
            if not row:
                insufficient.append(f"{sku} (not found)")
                continue
            available_qty = row["available_qty"] or 0
            if not allow_oversell and qty > available_qty:
                insufficient.append(f"{sku} (available {available_qty})")
                continue
            base_price = resolve_product_base_price(sku, row, price_overrides)
            price_floor = base_price * min_price_percent / 100
            submitted_price = parse_float(item.get("unit_price"), default=base_price)
            # Salesmen may discount down to the configured floor, never above
            # the resolved (standard or salesman-override) price.
            if submitted_price > base_price + 0.01 or submitted_price < price_floor - 0.01:
                price_violations.append(
                    f"{sku} (allowed {price_floor:.2f}-{base_price:.2f})"
                )
                continue
            valid_items.append((sku, qty, row, round(submitted_price, 2)))

        if insufficient:
            flash(
                "Not enough available stock for: " + ", ".join(insufficient),
                "error",
            )
            return redirect(url_for("catalog", customer_id=customer_id))
        if price_violations:
            flash(
                "Unit price outside the allowed range for: " + ", ".join(price_violations),
                "error",
            )
            return redirect(url_for("catalog", customer_id=customer_id))

        cutoff_iso = (datetime.utcnow() - timedelta(minutes=5)).isoformat()
        duplicate_order_number = has_recent_duplicate_order(
            conn,
            customer_id,
            submitter_name,
            valid_items,
            cutoff_iso,
        )
        if duplicate_order_number:
            flash(
                f"A matching order was already submitted recently ({duplicate_order_number}).",
                "error",
            )
            return redirect(url_for("orders_list", view="history"))

        order_number = generate_order_number(conn)
        created_at = now_iso()
        # Start as 'pending'. The status is only promoted to 'exported' after
        # the Google Sheets export actually succeeds below. Marking it
        # 'exported' up front is unsafe: if the export call fails or the process
        # dies before we can update the row, the order would be permanently
        # (and wrongly) recorded as exported, and the retry sweep would never
        # pick it up.
        export_status = "pending"
        order_status = "submitted"
        conn.execute(
            "INSERT INTO orders (order_number, customer_id, created_at, export_status, order_status, submitted_by, remarks) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                order_number,
                customer_id,
                created_at,
                export_status,
                order_status,
                submitter_name,
                order_remarks,
            ),
        )
        order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        order_rows = []
        for sku, qty, row, unit_price in valid_items:
            conn.execute(
                "INSERT INTO order_items (order_id, sku, title_snapshot, price_snapshot, qty) "
                "VALUES (?, ?, ?, ?, ?)",
                (order_id, sku, row["title"], unit_price, qty),
            )
            order_rows.append({"sku": sku, "qty": qty, "price": unit_price})
        adjust_reserved_stock(conn, order_id, 1)
        log_audit(
            conn,
            "order_placed",
            "orders",
            {
                "order_number": order_number,
                "customer_id": customer_id,
                "item_count": len(order_rows),
            },
        )
        notification_title = f"New order {order_number}"
        notification_message = (
            f"{customer['name']} submitted an order with {len(order_rows)} items."
        )
        notification_link = url_for("orders_list", view="history")
        for role in ("warehouse", "admin"):
            create_notification(
                conn,
                notification_title,
                notification_message,
                audience_role=role,
                priority="info",
                action_url=notification_link,
            )
        # The cart has become an order: drop the buyer's saved draft so the
        # next order for this buyer starts empty instead of re-offering the
        # items that were just ordered.
        conn.execute("DELETE FROM drafts WHERE customer_id = ?", (customer_id,))
        conn.commit()

    export_warning = None
    if order_rows:
        export_fn = getattr(google_sheets, "export_order_rows", None)
        try:
            if export_fn:
                success, message = export_fn(
                    order_number,
                    customer["name"],
                    order_rows,
                    remarks=order_remarks,
                )
            else:
                success = False
                message = "Export function unavailable."
        except Exception as exc:  # noqa: BLE001 - never fail the order on export
            success = False
            message = f"Google Sheets export failed: {exc}"

        final_status = "exported" if success else "export_failed"
        if not success:
            export_warning = message
        with get_db() as conn:
            conn.execute(
                "UPDATE orders SET export_status = ? WHERE order_number = ?",
                (final_status, order_number),
            )
            conn.commit()

    # Redirect instead of answering the POST directly: refreshing or going
    # back to the confirmation can no longer try to place the order again.
    if export_warning:
        session["order_notice"] = {"order_number": order_number, "message": export_warning}
    return redirect(url_for("order_placed", order_number=order_number))


@app.route("/orders/<order_number>/placed")
def order_placed(order_number):
    """Confirmation shown right after placing an order."""
    with get_db() as conn:
        order = conn.execute(
            "SELECT o.id, o.order_number, o.customer_id, o.export_status, o.submitted_by, "
            "COALESCE(c.name, '') AS customer_name "
            "FROM orders o LEFT JOIN customers c ON c.id = o.customer_id WHERE o.order_number = ?",
            (order_number,),
        ).fetchone()
        if not order or not can_see_order(order["submitted_by"]):
            flash("Order not found.", "error")
            return redirect(url_for("orders_list"))
        items = conn.execute(
            "SELECT qty, price_snapshot FROM order_items WHERE order_id = ?", (order["id"],)
        ).fetchall()
    notice = session.get("order_notice") or {}
    export_warning = notice.get("message") if notice.get("order_number") == order_number else None
    if not export_warning and order["export_status"] == "export_failed":
        export_warning = "It has not reached the Google Sheet yet."
    vat_rate = get_vat_rate()
    subtotal = sum((row["price_snapshot"] or 0) * (row["qty"] or 0) for row in items)
    vat_amount = subtotal * vat_rate
    return render_template(
        "order_success.html",
        order_number=order_number,
        customer_id=order["customer_id"],
        customer_name=order["customer_name"],
        item_count=len(items),
        export_warning=export_warning,
        currency_symbol=load_settings()["currency_symbol"],
        subtotal=subtotal,
        vat_rate=vat_rate,
        vat_amount=vat_amount,
        total_amount=subtotal + vat_amount,
    )


@app.route("/orders/<order_number>/pdf")
def order_pdf(order_number):
    """One order as a PDF, to send to the buyer."""
    with get_db() as conn:
        exists = conn.execute(
            "SELECT submitted_by FROM orders WHERE order_number = ?", (order_number,)
        ).fetchone()
    if not exists or not can_see_order(exists["submitted_by"]):
        flash("Order not found.", "error")
        return redirect(url_for("orders_list"))
    response = export_orders([order_number], as_pdf=True)
    disposition = "inline" if request.args.get("view") else "attachment"
    response.headers["Content-Disposition"] = f"{disposition}; filename={order_number}.pdf"
    return response


@app.route("/review_order", methods=["POST"])
def review_order():
    customer_id = request.form.get("customer_id")
    items_json = request.form.get("items_json", "[]")
    try:
        items = json.loads(items_json)
    except json.JSONDecodeError:
        items = []

    if not customer_id or not items:
        flash("No items selected.", "error")
        return redirect(url_for("home"))

    salesman_id = session.get("user", {}).get("id")
    min_price_percent = get_min_price_percent()
    with get_db() as conn:
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (customer_id,)
        ).fetchone()
        if not customer:
            flash("Customer not found.", "error")
            return redirect(url_for("home"))

        price_overrides = get_salesman_price_overrides(conn, salesman_id)
        order_items = []
        for item in items:
            sku = item.get("sku")
            qty = int(item.get("qty", 0))
            if qty <= 0:
                continue
            product = conn.execute(
                "SELECT sku, title, price, price_cash, price_credit, image_url, image_url_1, image_url_2, image_url_3, image_url_4 FROM products WHERE sku = ?",
                (sku,),
            ).fetchone()
            if not product:
                continue
            price_base = resolve_product_base_price(sku, product, price_overrides)
            price_floor = round(price_base * min_price_percent / 100, 2)
            order_items.append(
                {
                    "sku": product["sku"],
                    "title": product["title"],
                    "price_cash": product["price_cash"],
                    "price_base": price_base,
                    "price_floor": price_floor,
                    "qty": qty,
                    "image_url": product["image_url"]
                    or product["image_url_1"]
                    or product["image_url_2"]
                    or product["image_url_3"]
                    or product["image_url_4"],
                }
            )

    if not order_items:
        flash("No valid items to review.", "error")
        return redirect(url_for("catalog", customer_id=customer_id))

    return render_template(
        "review_order.html",
        customer=customer,
        credit_warning=get_credit_warning(customer),
        items=order_items,
        currency_symbol=load_settings()["currency_symbol"],
        vat_rate=get_vat_rate(),
        can_edit_price=min_price_percent < 100,
    )


@app.route("/save_draft", methods=["POST"])
def save_draft():
    customer_id = request.form.get("customer_id")
    items_json = request.form.get("items_json", "[]")
    if not customer_id:
        return {"success": False, "message": "Customer is required."}, 400
    try:
        items = json.loads(items_json)
    except json.JSONDecodeError:
        return {"success": False, "message": "Invalid draft data."}, 400
    if not items:
        # Saving an empty cart (the catalog's "Clear cart") removes the buyer's
        # draft, so cleared items don't reappear on the next visit.
        with get_db() as conn:
            conn.execute("DELETE FROM drafts WHERE customer_id = ?", (customer_id,))
            conn.commit()
        return {"success": True, "draft_id": None, "cleared": True}

    with get_db() as conn:
        draft = conn.execute(
            "SELECT id FROM drafts WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
        if draft:
            conn.execute(
                "UPDATE drafts SET items_json = ?, updated_at = ? WHERE id = ?",
                (items_json, now_iso(), draft["id"]),
            )
            draft_id = draft["id"]
        else:
            conn.execute(
                "INSERT INTO drafts (customer_id, items_json, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (customer_id, items_json, now_iso(), now_iso()),
            )
            draft_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()

    return {"success": True, "draft_id": draft_id}


@app.route("/drafts")
def drafts_list():
    with get_db() as conn:
        drafts = conn.execute(
            "SELECT d.id, d.items_json, d.updated_at, c.id AS customer_id, c.name AS customer_name "
            "FROM drafts d JOIN customers c ON d.customer_id = c.id "
            "ORDER BY d.updated_at DESC"
        ).fetchall()
        products = conn.execute(
            "SELECT sku, price_credit, price FROM products"
        ).fetchall()
    price_lookup = {
        row["sku"]: row["price_credit"] if row["price_credit"] is not None else row["price"]
        for row in products
    }
    draft_summaries = []
    for draft in drafts:
        try:
            items = json.loads(draft["items_json"])
        except json.JSONDecodeError:
            items = []
        total_qty = sum(int(item.get("qty", 0)) for item in items)
        total_amount = sum(
            price_lookup.get(item.get("sku"), 0) * int(item.get("qty", 0))
            for item in items
        )
        draft_summaries.append(
            {
                "id": draft["id"],
                "customer_id": draft["customer_id"],
                "customer_name": draft["customer_name"],
                "updated_at": draft["updated_at"],
                "total_qty": total_qty,
                "total_amount": total_amount,
            }
        )
    return render_template("drafts_list.html", drafts=draft_summaries)


@app.route("/drafts/<int:draft_id>/delete", methods=["POST"])
def delete_draft(draft_id):
    with get_db() as conn:
        conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))
        conn.commit()
    flash("Draft cleared.", "success")
    return redirect(url_for("drafts_list"))


@app.route("/orders")
def orders_list():
    buyer_query = request.args.get("buyer", "").strip()
    order_query = request.args.get("order_id", "").strip()
    status_filter = request.args.get("status", "").strip()
    salesman_filter = request.args.get("salesman", "").strip()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    view_filter = get_orders_view_param()
    limit_raw = request.args.get("limit", "50").strip()
    try:
        limit_value = min(max(int(limit_raw), 10), 200)
    except ValueError:
        limit_value = 50
    page_raw = request.args.get("page", "1").strip()
    try:
        page_value = max(int(page_raw), 1)
    except ValueError:
        page_value = 1
    offset_value = (page_value - 1) * limit_value

    filters = []
    params = []
    scope_sql, scope_params = order_scope("o")
    if scope_sql:
        filters.append(scope_sql)
        params.extend(scope_params)
    if view_filter == "live":
        filters.append("o.order_status NOT IN ('delivered', 'cancelled')")
    if buyer_query:
        filters.append("c.name LIKE ?")
        params.append(f"%{buyer_query}%")
    if order_query:
        filters.append("o.order_number LIKE ?")
        params.append(f"%{order_query}%")
    if status_filter:
        filters.append("o.order_status = ?")
        params.append(status_filter)
    if salesman_filter:
        filters.append("o.submitted_by = ?")
        params.append(salesman_filter)
    date_clauses, date_params = created_between("o.created_at", start_date, end_date)
    filters.extend(date_clauses)
    params.extend(date_params)
    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""

    with get_db() as conn:
        orders = conn.execute(
            "SELECT o.order_number, o.created_at, o.export_status, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(o.submitted_by, 'Unknown') AS submitted_by, "
            "o.assigned_user_id, u.name AS assigned_user_name, "
            "COALESCE(c.name, 'Deleted buyer') AS customer_name, "
            "COALESCE(SUM(oi.price_snapshot * oi.qty), 0) AS total_amount, "
            "COALESCE(SUM(oi.qty), 0) AS total_qty "
            "FROM orders o "
            "LEFT JOIN customers c ON o.customer_id = c.id "
            "LEFT JOIN users u ON o.assigned_user_id = u.id "
            "LEFT JOIN order_items oi ON o.id = oi.order_id "
            f"{where_clause} "
            "GROUP BY o.id "
            "ORDER BY o.created_at DESC "
            "LIMIT ? OFFSET ?",
            (*params, limit_value + 1, offset_value),
        ).fetchall()
        has_more = len(orders) > limit_value
        orders = orders[:limit_value]
        warehouse_users = conn.execute(
            "SELECT id, name FROM users WHERE role IN ('warehouse', 'admin') ORDER BY name"
        ).fetchall()
        salesmen = [] if scope_sql else conn.execute(
            "SELECT DISTINCT submitted_by FROM orders "
            "WHERE submitted_by IS NOT NULL AND submitted_by != '' "
            "ORDER BY submitted_by"
        ).fetchall()
    return render_template(
        "orders_list.html",
        orders=orders,
        warehouse_users=warehouse_users,
        salesmen=[row["submitted_by"] for row in salesmen],
        buyer_query=buyer_query,
        order_query=order_query,
        status_filter=status_filter,
        salesman_filter=salesman_filter,
        start_date=start_date,
        end_date=end_date,
        limit_value=limit_value,
        page_value=page_value,
        has_more=has_more,
        view_filter=view_filter,
    )


@app.route("/dashboard-mobile")
def dashboard_mobile():
    today_label = local_now().strftime("%Y-%m-%d")
    today_clauses, today_params = created_between("o.created_at", today_label, today_label)
    scope_sql, scope_params = order_scope("o")
    if scope_sql:
        today_clauses.append(scope_sql)
        today_params.extend(scope_params)
    with get_db() as conn:
        status_rows = conn.execute(
            "SELECT COALESCE(o.order_status, 'submitted') AS status, COUNT(*) AS total "
            f"FROM orders o {('WHERE ' + scope_sql) if scope_sql else ''} GROUP BY status",
            scope_params,
        ).fetchall()
        status_counts = {row["status"]: row["total"] for row in status_rows}
        todays_orders = conn.execute(
            f"SELECT COUNT(*) FROM orders o WHERE {' AND '.join(today_clauses)}",
            today_params,
        ).fetchone()[0]

    pipeline = [
        ("submitted", "New", "inbox"),
        ("accepted", "Accepted", "check-circle"),
        ("packed", "Packed", "package"),
        ("shipped", "Shipped", "truck"),
        ("delivered", "Delivered", "check"),
        ("cancelled", "Cancelled", "x-circle"),
    ]
    tiles = [
        {
            "status": status,
            "label": label,
            "icon": icon_name,
            "count": status_counts.get(status, 0),
            "link": url_for("orders_mobile", status=status),
        }
        for status, label, icon_name in pipeline
    ]
    total_orders = sum(tile["count"] for tile in tiles)
    open_orders = sum(
        tile["count"] for tile in tiles if tile["status"] not in ("delivered", "cancelled")
    )
    return render_template(
        "dashboard_mobile.html",
        tiles=tiles,
        today_label=today_label,
        todays_orders=todays_orders,
        total_orders=total_orders,
        open_orders=open_orders,
        today_link=url_for("orders_mobile", start_date=today_label, end_date=today_label),
    )


@app.route("/orders-mobile")
def orders_mobile():
    status_filter = request.args.get("status", "").strip().lower()
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()
    sort_dir = "asc" if request.args.get("sort", "").strip().lower() == "asc" else "desc"

    filters = []
    params = []
    scope_sql, scope_params = order_scope("o")
    if scope_sql:
        filters.append(scope_sql)
        params.extend(scope_params)
    if status_filter:
        filters.append("COALESCE(o.order_status, 'submitted') = ?")
        params.append(status_filter)
    date_clauses, date_params = created_between("o.created_at", start_date, end_date)
    filters.extend(date_clauses)
    params.extend(date_params)
    where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""
    order_by_sql = "ASC" if sort_dir == "asc" else "DESC"

    with get_db() as conn:
        orders = conn.execute(
            "SELECT o.order_number, o.created_at, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(c.name, 'Deleted buyer') AS customer_name, "
            "c.phone AS customer_phone, c.email AS customer_email, "
            "COALESCE(SUM(oi.price_snapshot * oi.qty), 0) AS total_amount "
            "FROM orders o "
            "LEFT JOIN customers c ON o.customer_id = c.id "
            "LEFT JOIN order_items oi ON o.id = oi.order_id "
            f"{where_clause} "
            "GROUP BY o.id "
            f"ORDER BY o.created_at {order_by_sql} "
            "LIMIT 200",
            params,
        ).fetchall()

    order_cards = []
    for order in orders:
        parsed = to_local(order["created_at"])
        order_cards.append(
            {
                "order_number": order["order_number"],
                "order_status": order["order_status"],
                "customer_name": order["customer_name"],
                "customer_phone": order["customer_phone"],
                "customer_email": order["customer_email"],
                "total_amount": order["total_amount"],
                "year": parsed.strftime("%Y") if parsed else "",
                "day": parsed.strftime("%d") if parsed else "",
                "month": parsed.strftime("%b") if parsed else "",
            }
        )

    return render_template(
        "orders_mobile.html",
        orders=order_cards,
        status_filter=status_filter,
        start_date=start_date,
        end_date=end_date,
        sort_dir=sort_dir,
    )


@app.route("/orders/<order_number>/download")
def download_order(order_number):
    with get_db() as conn:
        order = conn.execute(
            "SELECT o.order_number, o.created_at, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(o.submitted_by, 'Unknown') AS submitted_by, "
            "c.name AS customer_name "
            "FROM orders o JOIN customers c ON o.customer_id = c.id "
            "WHERE o.order_number = ?",
            (order_number,),
        ).fetchone()
        if not order or not can_see_order(order["submitted_by"]):
            flash("Order not found.", "error")
            return redirect(url_for("orders_list"))
        items = conn.execute(
            "SELECT sku, title_snapshot, qty, price_snapshot "
            "FROM order_items WHERE order_id = "
            "(SELECT id FROM orders WHERE order_number = ?)",
            (order_number,),
        ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Order Number", sanitize_csv_cell(order["order_number"])])
    writer.writerow(["Customer", sanitize_csv_cell(order["customer_name"])])
    writer.writerow(["Salesman", sanitize_csv_cell(order["submitted_by"])])
    writer.writerow(["Status", sanitize_csv_cell(order["order_status"].capitalize())])
    writer.writerow(["Created At", export_timestamp(order["created_at"])])
    writer.writerow([])
    writer.writerow(["SKU", "Title", "Qty", "Price"])
    for item in items:
        writer.writerow(
            [
                sanitize_csv_cell(item["sku"]),
                sanitize_csv_cell(item["title_snapshot"]),
                item["qty"],
                f"{item['price_snapshot']:.2f}",
            ]
        )
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={order_number}.csv"
        },
    )


def export_orders(order_numbers, as_pdf=False):
    vat_rate = get_vat_rate()
    currency = load_settings()["currency_symbol"]
    with get_db() as conn:
        placeholders = ",".join("?" for _ in order_numbers)
        orders = conn.execute(
            "SELECT o.id, o.order_number, o.created_at, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(o.submitted_by, 'Unknown') AS submitted_by, "
            "c.name AS customer_name, "
            "c.phone AS customer_phone, c.address AS customer_address, c.city AS customer_city, "
            "c.state AS customer_state, c.country AS customer_country "
            f"FROM orders o JOIN customers c ON o.customer_id = c.id "
            f"WHERE o.order_number IN ({placeholders})",
            order_numbers,
        ).fetchall()
        if not orders:
            return Response(
                "No orders found.",
                mimetype="text/plain",
                headers={"Content-Disposition": "attachment; filename=orders.txt"},
            )
        order_map = {
            order["id"]: {
                "number": order["order_number"],
                "created_at": export_timestamp(order["created_at"]),
                "customer_name": order["customer_name"],
                "submitted_by": order["submitted_by"],
                "order_status": order["order_status"],
            }
            for order in orders
        }
        order_ids = [order["id"] for order in orders]
        items = conn.execute(
            "SELECT oi.order_id, oi.sku, oi.title_snapshot, oi.qty, oi.price_snapshot, "
            "COALESCE(p.image_url, p.image_url_1, p.image_url_2, p.image_url_3, p.image_url_4) "
            "AS image_url "
            "FROM order_items oi "
            "LEFT JOIN products p ON oi.sku = p.sku "
            f"WHERE oi.order_id IN ({','.join('?' for _ in order_ids)})",
            order_ids,
        ).fetchall()

    if as_pdf:
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            leftMargin=36,
            rightMargin=36,
            topMargin=36,
            bottomMargin=36,
        )
        styles = getSampleStyleSheet()
        title_style = styles["Title"]
        title_style.fontSize = 18
        title_style.leading = 22
        normal_style = styles["BodyText"]
        normal_style.leading = 14
        small_style = styles["BodyText"].clone("SmallBody")
        small_style.fontSize = 9
        small_style.leading = 11

        def format_customer_details(order):
            lines = [order["customer_name"]]
            address_parts = [
                order["customer_address"],
                order["customer_city"],
                order["customer_state"],
                order["customer_country"],
            ]
            address = ", ".join([part for part in address_parts if part])
            if address:
                lines.append(address)
            if order["customer_phone"]:
                lines.append(f"Phone: {order['customer_phone']}")
            return "<br/>".join(_pdf_text(line) for line in lines)

        def order_image_cell(url, allow_images=True):
            if not allow_images or not url:
                return Paragraph("—", styles["BodyText"])
            try:
                with urllib.request.urlopen(url, timeout=1) as response:
                    data = response.read()
                img = Image(io.BytesIO(data))
                img.drawWidth = 0.5 * inch
                img.drawHeight = 0.5 * inch
                return img
            except Exception:
                return Paragraph("—", styles["BodyText"])

        story = []
        for index, order in enumerate(orders):
            if index:
                story.append(PageBreak())
            story.extend(company_header_flowables(small_style))
            story.append(Paragraph("Sales Order", title_style))
            story.append(Spacer(1, 10))

            header_table = Table(
                [
                    [
                        Paragraph("<b>Order Number</b>", normal_style),
                        Paragraph(order["order_number"], normal_style),
                        Paragraph("<b>Order Date</b>", normal_style),
                        Paragraph(format_datetime(order["created_at"]), normal_style),
                    ],
                    [
                        Paragraph("<b>Customer</b>", normal_style),
                        Paragraph(format_customer_details(order), normal_style),
                        Paragraph("<b>Salesman</b>", normal_style),
                        Paragraph(_pdf_text(order["submitted_by"]), normal_style),
                    ],
                    [
                        Paragraph("<b>Status</b>", normal_style),
                        Paragraph(order["order_status"].capitalize(), normal_style),
                        Paragraph("", normal_style),
                        Paragraph("", normal_style),
                    ],
                ],
                colWidths=[1.1 * inch, 3.3 * inch, 1.1 * inch, 1.8 * inch],
            )
            header_table.setStyle(
                TableStyle(
                    [
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.grey),
                    ]
                )
            )
            story.append(header_table)
            story.append(Spacer(1, 12))

            order_items = [item for item in items if item["order_id"] == order["id"]]
            allow_images = len(order_items) <= 15
            item_rows = [
                [
                    Paragraph("<b>Image</b>", small_style),
                    Paragraph("<b>Item Code</b>", small_style),
                    Paragraph("<b>Description</b>", small_style),
                    Paragraph("<b>Qty</b>", small_style),
                    Paragraph("<b>Unit Price</b>", small_style),
                    Paragraph("<b>Line Total</b>", small_style),
                ]
            ]

            subtotal = 0
            for item in order_items:
                line_total = float(item["qty"]) * float(item["price_snapshot"])
                subtotal += line_total
                item_rows.append(
                    [
                        order_image_cell(item["image_url"], allow_images),
                        Paragraph(_pdf_text(item["sku"]), small_style),
                        Paragraph(_pdf_text(clean_product_title(item["title_snapshot"], item["sku"])), small_style),
                        Paragraph(str(item["qty"]), small_style),
                        Paragraph(f"{currency} {format_money(item['price_snapshot'])}", small_style),
                        Paragraph(f"{currency} {format_money(line_total)}", small_style),
                    ]
                )

            if not order_items:
                item_rows.append(
                    [
                        Paragraph("—", small_style),
                        Paragraph("No items", small_style),
                        Paragraph("No items", small_style),
                        Paragraph("0", small_style),
                        Paragraph("SAR 0.00", small_style),
                        Paragraph("SAR 0.00", small_style),
                    ]
                )

            items_table = Table(
                item_rows,
                colWidths=[
                    0.8 * inch,
                    1.2 * inch,
                    2.2 * inch,
                    0.7 * inch,
                    1.1 * inch,
                    1.1 * inch,
                ],
            )
            items_table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0eeeb")),
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                        ("ALIGN", (3, 1), (-1, -1), "RIGHT"),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            story.append(items_table)
            story.append(Spacer(1, 12))

            vat_amount = subtotal * vat_rate
            total_amount = subtotal + vat_amount
            totals_table = Table(
                [
                    ["Subtotal (Excl. VAT)", f"{currency} {format_money(subtotal)}"],
                    [f"VAT ({vat_rate * 100:g}%)", f"{currency} {format_money(vat_amount)}"],
                    ["Total (Incl. VAT)", f"{currency} {format_money(total_amount)}"],
                ],
                colWidths=[1.6 * inch, 1.4 * inch],
                hAlign="RIGHT",
            )
            totals_table.setStyle(
                TableStyle(
                    [
                        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                        ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#0f172a")),
                        ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                        ("LINEBELOW", (0, 0), (-1, 1), 0.5, colors.grey),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            story.append(totals_table)
            story.append(Spacer(1, 12))
            story.append(
                Paragraph(
                    "Prepared by: ____________________&nbsp;&nbsp;&nbsp;&nbsp;Approved by: ____________________",
                    small_style,
                )
            )

        doc.build(story)
        buffer.seek(0)
        return Response(
            buffer.getvalue(),
            mimetype="application/pdf",
            headers={"Content-Disposition": "attachment; filename=orders.pdf"},
        )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Order Number",
            "Customer",
            "Salesman",
            "Order Status",
            "Created At",
            "SKU",
            "Title",
            "Qty",
            "Price",
        ]
    )
    for item in items:
        order_info = order_map.get(item["order_id"], {})
        writer.writerow(
            [
                sanitize_csv_cell(order_info.get("number", "")),
                sanitize_csv_cell(order_info.get("customer_name", "")),
                sanitize_csv_cell(order_info.get("submitted_by", "")),
                sanitize_csv_cell((order_info.get("order_status", "") or "").capitalize()),
                order_info.get("created_at", ""),
                sanitize_csv_cell(item["sku"]),
                sanitize_csv_cell(item["title_snapshot"]),
                item["qty"],
                f"{item['price_snapshot']:.2f}",
            ]
        )
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders.csv"},
    )


def _pdf_text(value):
    """Plain text -> ReportLab paragraph markup (escaped, newlines kept)."""
    return str(escape(value or "")).replace("\n", "<br/>")


def company_header_flowables(small_style):
    """Seller block (Admin > Settings > Documents) for the top of PDFs."""
    cfg = load_settings()
    name = cfg["company_name"] or cfg["brand_name"]
    lines = [f"<font size=13><b>{_pdf_text(name)}</b></font>"]
    if cfg["company_address"]:
        lines.append(_pdf_text(cfg["company_address"]))
    contact = " · ".join(part for part in (cfg["company_phone"], cfg["company_email"]) if part)
    if contact:
        lines.append(_pdf_text(contact))
    ids = " · ".join(
        part
        for part in (
            f"VAT No. {cfg['company_vat_number']}" if cfg["company_vat_number"] else "",
            f"CR No. {cfg['company_cr_number']}" if cfg["company_cr_number"] else "",
        )
        if part
    )
    if ids:
        lines.append(_pdf_text(ids))
    style = small_style.clone("CompanyBlock")
    style.leading = 13
    logo = _pdf_logo(cfg)
    if logo is None:
        return [Paragraph("<br/>".join(lines), style), Spacer(1, 12)]
    style.alignment = TA_RIGHT
    header = Table([[logo, Paragraph("<br/>".join(lines), style)]], colWidths=[2.6 * inch, 4.9 * inch])
    header.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LINEBELOW", (0, 0), (-1, 0), 1, colors.HexColor("#373435")),
            ]
        )
    )
    return [header, Spacer(1, 12)]


def _pdf_logo(cfg, max_width=1.6 * inch, max_height=0.8 * inch):
    """The brand logo for PDF headers: the bundled Donetella logo, or an
    uploaded one stored under static/. None when there is no usable logo."""
    if uses_builtin_logo(cfg):
        path = BUILTIN_LOGO_PNG
    else:
        url = (cfg["brand_logo_url"] or "").split("?", 1)[0]
        if not url.startswith("/static/"):
            return None
        static_root = os.path.realpath(app.static_folder)
        path = os.path.realpath(os.path.join(static_root, url[len("/static/"):]))
        if not path.startswith(static_root + os.sep):
            return None
    try:
        reader = ImageReader(path)
        width, height = reader.getSize()
        scale = min(max_width / width, max_height / height)
        logo = Image(path, width=width * scale, height=height * scale)
    except Exception:
        return None
    logo.hAlign = "LEFT"
    return logo


def build_quotation_pdf(customer, quote_items, quote_ref, vat_rate, currency_symbol):
    """Build a shareable quotation PDF (with item images) from cart items that
    have not yet been committed as an order."""
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=36,
    )
    styles = getSampleStyleSheet()
    title_style = styles["Title"]
    title_style.fontSize = 18
    title_style.leading = 22
    normal_style = styles["BodyText"]
    normal_style.leading = 14
    small_style = styles["BodyText"].clone("SmallBody")
    small_style.fontSize = 9
    small_style.leading = 11

    def format_customer_details(customer_row):
        lines = [customer_row["name"]]
        address_parts = [
            customer_row["address"],
            customer_row["city"],
            customer_row["state"],
            customer_row["country"],
        ]
        address = ", ".join([part for part in address_parts if part])
        if address:
            lines.append(address)
        if customer_row["phone"]:
            lines.append(f"Phone: {customer_row['phone']}")
        return "<br/>".join(_pdf_text(line) for line in lines)

    def image_cell(url, allow_images=True):
        if not allow_images or not url:
            return Paragraph("—", styles["BodyText"])
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                data = response.read()
            img = Image(io.BytesIO(data))
            img.drawWidth = 0.5 * inch
            img.drawHeight = 0.5 * inch
            return img
        except Exception:
            return Paragraph("—", styles["BodyText"])

    cfg = load_settings()
    today = local_now()
    valid_until = (today + timedelta(days=cfg["quotation_valid_days"])).strftime("%d %b %Y")

    story = company_header_flowables(small_style)
    story += [Paragraph("Quotation", title_style), Spacer(1, 10)]

    header_table = Table(
        [
            [
                Paragraph("<b>Quotation Ref</b>", normal_style),
                Paragraph(quote_ref, normal_style),
                Paragraph("<b>Date</b>", normal_style),
                Paragraph(today.strftime("%d %b %Y"), normal_style),
            ],
            [
                Paragraph("<b>Customer</b>", normal_style),
                Paragraph(format_customer_details(customer), normal_style),
                Paragraph("<b>Valid Until</b>", normal_style),
                Paragraph(valid_until, normal_style),
            ],
        ],
        colWidths=[1.1 * inch, 3.3 * inch, 1.1 * inch, 1.8 * inch],
    )
    header_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.grey),
            ]
        )
    )
    story.append(header_table)
    story.append(Spacer(1, 12))

    allow_images = len(quote_items) <= 15
    item_rows = [
        [
            Paragraph("<b>Image</b>", small_style),
            Paragraph("<b>Item Code</b>", small_style),
            Paragraph("<b>Description</b>", small_style),
            Paragraph("<b>Qty</b>", small_style),
            Paragraph("<b>Unit Price</b>", small_style),
            Paragraph("<b>Line Total</b>", small_style),
        ]
    ]

    subtotal = 0.0
    for item in quote_items:
        line_total = float(item["qty"]) * float(item["unit_price"])
        subtotal += line_total
        item_rows.append(
            [
                image_cell(item["image_url"], allow_images),
                Paragraph(item["sku"], small_style),
                Paragraph(_pdf_text(clean_product_title(item["title"], item["sku"])), small_style),
                Paragraph(str(item["qty"]), small_style),
                Paragraph(f"{currency_symbol} {format_money(item['unit_price'])}", small_style),
                Paragraph(f"{currency_symbol} {format_money(line_total)}", small_style),
            ]
        )

    items_table = Table(
        item_rows,
        colWidths=[0.8 * inch, 1.2 * inch, 2.2 * inch, 0.7 * inch, 1.1 * inch, 1.1 * inch],
    )
    items_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0eeeb")),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("ALIGN", (3, 1), (-1, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(items_table)
    story.append(Spacer(1, 12))

    vat_amount = subtotal * vat_rate
    total_amount = subtotal + vat_amount
    totals_table = Table(
        [
            ["Subtotal (Excl. VAT)", f"{currency_symbol} {format_money(subtotal)}"],
            [f"VAT ({vat_rate * 100:g}%)", f"{currency_symbol} {format_money(vat_amount)}"],
            ["Total (Incl. VAT)", f"{currency_symbol} {format_money(total_amount)}"],
        ],
        colWidths=[1.6 * inch, 1.4 * inch],
        hAlign="RIGHT",
    )
    totals_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("TEXTCOLOR", (0, 0), (-1, -1), colors.HexColor("#0f172a")),
                ("FONTNAME", (0, 2), (-1, 2), "Helvetica-Bold"),
                ("LINEBELOW", (0, 0), (-1, 1), 0.5, colors.grey),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(totals_table)
    story.append(Spacer(1, 14))
    story.append(
        Paragraph(
            "This is a price quotation, not a tax invoice or order confirmation. "
            "Prices are subject to stock availability at the time of ordering.",
            small_style,
        )
    )
    if cfg["quotation_notes"]:
        story.append(Spacer(1, 10))
        story.append(Paragraph("<b>Terms &amp; notes</b>", small_style))
        story.append(Paragraph(_pdf_text(cfg["quotation_notes"]), small_style))

    doc.build(story)
    buffer.seek(0)
    return buffer.getvalue()


@app.route("/quotation", methods=["POST"])
def quotation():
    customer_id = request.form.get("customer_id")
    items_json = request.form.get("items_json", "[]")
    try:
        items = json.loads(items_json)
    except json.JSONDecodeError:
        items = []

    if not customer_id or not items:
        flash("No items to quote.", "error")
        return redirect(url_for("home"))

    salesman_id = session.get("user", {}).get("id")
    min_price_percent = get_min_price_percent()
    with get_db() as conn:
        customer = conn.execute(
            "SELECT * FROM customers WHERE id = ?", (customer_id,)
        ).fetchone()
        if not customer:
            flash("Customer not found.", "error")
            return redirect(url_for("home"))

        price_overrides = get_salesman_price_overrides(conn, salesman_id)
        price_violations = []
        quote_items = []
        for item in items:
            sku = item.get("sku")
            qty = int(item.get("qty", 0))
            if qty <= 0 or not sku:
                continue
            product = conn.execute(
                "SELECT sku, title, price, price_credit, image_url, image_url_1, "
                "image_url_2, image_url_3, image_url_4 FROM products WHERE sku = ?",
                (sku,),
            ).fetchone()
            if not product:
                continue
            base_price = resolve_product_base_price(sku, product, price_overrides)
            price_floor = base_price * min_price_percent / 100
            unit_price = parse_float(item.get("unit_price"), default=base_price)
            # Reject rather than silently clamp: a quotation should never show
            # a different price than what the salesman asked for, or place_order
            # could later refuse the exact price already shared with the customer.
            if unit_price > base_price + 0.01 or unit_price < price_floor - 0.01:
                price_violations.append(
                    f"{sku} (allowed {price_floor:.2f}-{base_price:.2f})"
                )
                continue
            quote_items.append(
                {
                    "sku": sku,
                    "title": product["title"],
                    "qty": qty,
                    "unit_price": round(unit_price, 2),
                    "image_url": product["image_url"]
                    or product["image_url_1"]
                    or product["image_url_2"]
                    or product["image_url_3"]
                    or product["image_url_4"],
                }
            )

        if price_violations:
            flash(
                "Unit price outside the allowed range for: " + ", ".join(price_violations),
                "error",
            )
            return redirect(url_for("catalog", customer_id=customer_id))
        if not quote_items:
            flash("No valid items to quote.", "error")
            return redirect(url_for("catalog", customer_id=customer_id))

        quote_ref = f"QUO-{local_now().strftime('%Y%m%d-%H%M%S')}"
        log_audit(
            conn,
            "quotation_generated",
            "quotations",
            {"customer_id": customer_id, "item_count": len(quote_items), "quote_ref": quote_ref},
        )
        conn.commit()

    pdf_bytes = build_quotation_pdf(
        customer,
        quote_items,
        quote_ref,
        get_vat_rate(),
        load_settings()["currency_symbol"],
    )
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={quote_ref}.pdf"},
    )


@app.route("/orders/<order_number>/status", methods=["POST"])
def update_order_status(order_number):
    warehouse_guard = require_warehouse()
    if warehouse_guard:
        return warehouse_guard
    new_status = request.form.get("order_status", "").strip()
    view_filter = get_orders_view_param()
    allowed = {"submitted", "accepted", "packed", "shipped", "delivered", "cancelled"}
    if new_status not in allowed:
        flash("Invalid status.", "error")
        return redirect(url_for("orders_list", view=view_filter))
    with get_db() as conn:
        ensure_reserved_stock(conn)
        order = conn.execute(
            "SELECT id, order_status FROM orders WHERE order_number = ?",
            (order_number,),
        ).fetchone()
        if not order:
            flash("Order not found.", "error")
            return redirect(url_for("orders_list", view=view_filter))
        reserved_statuses = {"submitted", "accepted", "packed", "shipped"}
        was_reserved = order["order_status"] in reserved_statuses
        will_reserve = new_status in reserved_statuses
        conn.execute(
            "UPDATE orders SET order_status = ? WHERE order_number = ?",
            (new_status, order_number),
        )
        if was_reserved != will_reserve:
            adjust_reserved_stock(conn, order["id"], 1 if will_reserve else -1)
        log_audit(
            conn,
            "order_status_update",
            "orders",
            {
                "order_number": order_number,
                "from_status": order["order_status"],
                "to_status": new_status,
            },
        )
        conn.commit()
    flash(f"Order {order_number} updated.", "success")
    return redirect(url_for("orders_list", view=view_filter))


@app.route("/orders/<order_number>/assign", methods=["POST"])
def assign_order(order_number):
    warehouse_guard = require_warehouse()
    if warehouse_guard:
        return warehouse_guard
    assignee_id = request.form.get("assigned_user_id")
    view_filter = get_orders_view_param()
    with get_db() as conn:
        conn.execute(
            "UPDATE orders SET assigned_user_id = ? WHERE order_number = ?",
            (assignee_id or None, order_number),
        )
        log_audit(
            conn,
            "order_assign",
            "orders",
            {"order_number": order_number, "assigned_user_id": assignee_id or None},
        )
        conn.commit()
    flash(f"Order {order_number} assigned.", "success")
    return redirect(url_for("orders_list", view=view_filter))


@app.route("/orders/<order_number>/items")
def order_items(order_number):
    with get_db() as conn:
        order = conn.execute(
            "SELECT o.id, o.order_number, o.created_at, o.remarks, o.export_status, "
            "COALESCE(o.order_status, 'submitted') AS order_status, "
            "COALESCE(o.submitted_by, 'Unknown') AS submitted_by, "
            "c.id AS customer_id, c.name AS customer_name "
            "FROM orders o LEFT JOIN customers c ON o.customer_id = c.id "
            "WHERE o.order_number = ?",
            (order_number,),
        ).fetchone()
        if not order or not can_see_order(order["submitted_by"]):
            return {"error": "Not found"}, 404
        items = conn.execute(
            "SELECT oi.sku, oi.title_snapshot, oi.qty, oi.price_snapshot, "
            "COALESCE(p.image_url, p.image_url_1, p.image_url_2, p.image_url_3, p.image_url_4) AS image_url "
            "FROM order_items oi "
            "LEFT JOIN products p ON oi.sku = p.sku "
            "WHERE oi.order_id = ?",
            (order["id"],),
        ).fetchall()
    return {
        "order_number": order["order_number"],
        "customer_name": order["customer_name"] or "",
        "created_at": order["created_at"],
        "created_label": format_datetime(order["created_at"]),
        "order_status": order["order_status"],
        "export_status": order["export_status"],
        "submitted_by": order["submitted_by"],
        "remarks": order["remarks"] or "",
        "vat_rate": get_vat_rate(),
        "currency": load_settings()["currency_symbol"],
        "download_url": url_for("download_order", order_number=order["order_number"]),
        "pdf_url": url_for("order_pdf", order_number=order["order_number"]),
        "reorder_url": (
            url_for("reorder", order_number=order["order_number"]) if order["customer_id"] else None
        ),
        "customer_url": (
            url_for("customer_detail", customer_id=order["customer_id"]) if order["customer_id"] else None
        ),
        "items": [
            {
                "sku": item["sku"],
                "title": item["title_snapshot"],
                "display_title": clean_product_title(item["title_snapshot"], item["sku"]),
                **split_product_title(item["title_snapshot"], item["sku"]),
                "qty": item["qty"],
                "price": item["price_snapshot"],
                "image_url": item["image_url"],
            }
            for item in items
        ],
    }


@app.route("/orders/<order_number>/reorder", methods=["POST"])
def reorder(order_number):
    """Put an earlier order's items into the buyer's cart and open the catalog."""
    with get_db() as conn:
        order = conn.execute(
            "SELECT o.id, o.customer_id, o.submitted_by, c.name AS customer_name "
            "FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.order_number = ?",
            (order_number,),
        ).fetchone()
        if not order or not can_see_order(order["submitted_by"]):
            flash("Order not found.", "error")
            return redirect(url_for("orders_list"))
        rows = conn.execute(
            "SELECT oi.sku, SUM(oi.qty) AS qty, p.is_active AS is_active "
            "FROM order_items oi LEFT JOIN products p ON p.sku = oi.sku "
            "WHERE oi.order_id = ? GROUP BY oi.sku ORDER BY MIN(oi.id)",
            (order["id"],),
        ).fetchall()
        items = [{"sku": row["sku"], "qty": int(row["qty"] or 0)} for row in rows if row["is_active"] and row["qty"]]
        missing = len(rows) - len(items)
        if not items:
            flash("None of the products in that order are in the catalogue any more.", "error")
            return redirect(url_for("customer_detail", customer_id=order["customer_id"]))
        conn.execute("DELETE FROM drafts WHERE customer_id = ?", (order["customer_id"],))
        conn.execute(
            "INSERT INTO drafts (customer_id, items_json, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (order["customer_id"], json.dumps(items), now_iso(), now_iso()),
        )
        draft_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
    note = f"{len(items)} item{'' if len(items) == 1 else 's'} from {order_number} added to the cart."
    if missing:
        note += f" {missing} no longer in the catalogue {'was' if missing == 1 else 'were'} left out."
    flash(note + " Quantities above the available stock are reduced.", "success")
    return redirect(url_for("catalog", customer_id=order["customer_id"], draft_id=draft_id))


@app.route("/orders/bulk_action", methods=["POST"])
def orders_bulk_action():
    warehouse_guard = require_warehouse()
    if warehouse_guard:
        return warehouse_guard
    action = request.form.get("bulk_action")
    order_numbers = request.form.get("order_numbers", "")
    order_list = [num for num in order_numbers.split(",") if num]
    view_filter = get_orders_view_param()
    if not order_list:
        flash("Select at least one order.", "error")
        return redirect(url_for("orders_list", view=view_filter))
    if action == "status":
        new_status = request.form.get("bulk_status", "").strip()
        allowed = {"submitted", "accepted", "packed", "shipped", "delivered", "cancelled"}
        if new_status not in allowed:
            flash("Invalid status.", "error")
            return redirect(url_for("orders_list", view=view_filter))
        with get_db() as conn:
            ensure_reserved_stock(conn)
            reserved_statuses = {"submitted", "accepted", "packed", "shipped"}
            orders = conn.execute(
                f"SELECT id, order_status FROM orders WHERE order_number IN ({','.join('?' for _ in order_list)})",
                order_list,
            ).fetchall()
            for order in orders:
                was_reserved = order["order_status"] in reserved_statuses
                will_reserve = new_status in reserved_statuses
                if was_reserved != will_reserve:
                    adjust_reserved_stock(conn, order["id"], 1 if will_reserve else -1)
            conn.execute(
                f"UPDATE orders SET order_status = ? WHERE order_number IN ({','.join('?' for _ in order_list)})",
                (new_status, *order_list),
            )
            log_audit(
                conn,
                "order_bulk_status_update",
                "orders",
                {"order_numbers": order_list, "to_status": new_status},
            )
            conn.commit()
        flash("Orders updated.", "success")
        return redirect(url_for("orders_list", view=view_filter))
    if action in {"export_csv", "export_pdf"}:
        return export_orders(order_list, action == "export_pdf")
    flash("Unsupported action.", "error")
    return redirect(url_for("orders_list", view=view_filter))


# Where each Admin action lands afterwards (the section it was made from).
ADMIN_ACTION_SECTIONS = {
    "upload_catalogue": "catalogue",
    "sync_stock": "catalogue",
    "adjust_stock": "catalogue",
    "retry_exports": "overview",
    "backup_now": "overview",
    "refresh_pictures": "images",
    "add_category_image": "images",
    "add_subcategory_image": "images",
    "add_sub_subcategory_image": "images",
    "delete_category_image": "images",
    "delete_subcategory_image": "images",
    "delete_sub_subcategory_image": "images",
    "toggle_product_visibility": "products",
    "bulk_delete_products": "products",
    "set_salesman_price": "pricing",
    "clear_salesman_price": "pricing",
    "add_customer": "customers",
    "update_customer": "customers",
    "delete_customer": "customers",
    "add_user": "users",
    "delete_user": "users",
    "update_user_role": "users",
    "reset_user_password": "users",
    "create_notification": "notifications",
    "delete_notification": "notifications",
    "save_settings": "settings",
}
_SECTION_RE = re.compile(r"^[a-z_]+(/[a-z_]+)?$")


def admin_return_url(action):
    """Back to the Admin section the form was sent from, keeping its filters."""
    section = request.form.get("return_section", "").strip()
    if not _SECTION_RE.match(section):
        section = ADMIN_ACTION_SECTIONS.get(action, "overview")
    base = url_for("admin")
    referrer = urlparse(request.referrer or "")
    if referrer.netloc == request.host and referrer.path == base and referrer.query:
        base = f"{base}?{referrer.query}"
    return f"{base}#{section}"


# --- Sales insights (Admin > Insights) --------------------------------------
INSIGHT_PERIODS = (
    ("month", "This month"),
    ("last_month", "Last month"),
    ("30d", "Last 30 days"),
    ("12w", "Last 12 weeks"),
    ("year", "This year"),
)
INSIGHT_DEFAULT_PERIOD = "30d"
QUIET_AFTER_DAYS = 30


def _insight_window(key, today):
    """Local calendar days (inclusive) of a period and of the one it is compared with."""
    if key == "month":
        start, end = today.replace(day=1), today
        last_of_before = start - timedelta(days=1)
        before_start = last_of_before.replace(day=1)
        before_end = min(before_start + (end - start), last_of_before)
        versus = "the same days last month"
    elif key == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        before_end = start - timedelta(days=1)
        before_start = before_end.replace(day=1)
        versus = "the month before"
    elif key == "12w":
        start, end = today - timedelta(days=83), today
        before_end = start - timedelta(days=1)
        before_start = before_end - timedelta(days=83)
        versus = "the 12 weeks before"
    elif key == "year":
        start, end = date(today.year, 1, 1), today
        before_start = date(today.year - 1, 1, 1)
        before_end = before_start + (end - start)
        versus = "the same period last year"
    else:
        start, end = today - timedelta(days=29), today
        before_end = start - timedelta(days=1)
        before_start = before_end - timedelta(days=29)
        versus = "the 30 days before"
    return start, end, before_start, before_end, versus


def _day_label(day, with_year=False):
    return f"{day.day} {day.strftime('%b %Y' if with_year else '%b')}"


def _range_label(start, end):
    if start == end:
        return _day_label(start, True)
    if start.year != end.year:
        return f"{_day_label(start, True)} – {_day_label(end, True)}"
    if start.month == end.month:
        return f"{start.day} – {_day_label(end, True)}"
    return f"{_day_label(start)} – {_day_label(end, True)}"


def _insight_buckets(key, start, end):
    """Empty chart columns for the period: days, weeks or months."""
    buckets = []
    days = (end - start).days + 1
    if key == "year":
        unit = "month"
        month = start
        while month <= end:
            following = date(month.year + (month.month // 12), (month.month % 12) + 1, 1)
            last = min(following - timedelta(days=1), end)
            buckets.append({"start": month, "end": last, "label": month.strftime("%b"),
                            "title": month.strftime("%B %Y")})
            month = following
    elif days > 31:
        unit = "week"
        day = start
        while day <= end:
            last = min(day + timedelta(days=6), end)
            buckets.append({"start": day, "end": last, "label": _day_label(day),
                            "title": _range_label(day, last)})
            day = last + timedelta(days=1)
    else:
        unit = "day"
        for offset in range(days):
            day = start + timedelta(days=offset)
            buckets.append({"start": day, "end": day, "label": _day_label(day),
                            "title": f"{day.strftime('%a')} {_day_label(day, True)}"})
    # Label a handful of columns, counted back from the newest so today is named.
    most = 12 if unit == "month" else 7
    every = max(1, math.ceil(len(buckets) / most))
    shown = 0
    for index in range(len(buckets) - 1, -1, -1):
        bucket = buckets[index]
        bucket.update(revenue=0.0, orders=0, units=0, show_label=False, minor_label=False)
        if (len(buckets) - 1 - index) % every == 0:
            bucket["show_label"] = True
            bucket["minor_label"] = shown % 2 == 1  # dropped on narrow screens
            shown += 1
    return unit, buckets


def _axis_ticks(peak):
    """Round axis values from 0 up to just past `peak`, in at most five steps."""
    if peak <= 0:
        return [0.0, 1.0]
    magnitude = 10 ** math.floor(math.log10(peak))
    for scale in (magnitude / 10, magnitude, magnitude * 10):
        for nice in (1, 2, 2.5, 5):
            step = nice * scale
            count = math.ceil(peak / step - 1e-9)
            if count <= 5:
                return [step * index for index in range(count + 1)]
    return [0.0, float(peak)]


def _axis_label(value, top):
    """One style per axis: in full under 10,000, compact (10K, 1.5M) above."""
    if not value:
        return "0"
    if top >= 1_000_000:
        return f"{value / 1_000_000:g}M"
    if top >= 10_000:
        return f"{value / 1_000:g}K"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}".rstrip("0").rstrip(".")


def _change(current, previous):
    """Percent change against the earlier period, or None when there is nothing to compare."""
    if not previous:
        return None
    return round((current - previous) / previous * 100, 1)


def build_insights(conn, period_key):
    """Everything the Insights section shows for one period.

    Cancelled orders are left out; days are days in the business time zone.
    """
    valid = {key for key, _ in INSIGHT_PERIODS}
    key = period_key if period_key in valid else INSIGHT_DEFAULT_PERIOD
    tz = app_tz()
    today = timeutil.local_now(tz).date()
    start, end, before_start, before_end, versus = _insight_window(key, today)
    unit, buckets = _insight_buckets(key, start, end)

    clauses, params = created_between("o.created_at", before_start, end)
    rows = conn.execute(
        "SELECT o.id, o.created_at, o.customer_id, TRIM(COALESCE(o.submitted_by, '')) AS seller, "
        "COALESCE(SUM(oi.qty * oi.price_snapshot), 0) AS total, COALESCE(SUM(oi.qty), 0) AS units "
        "FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
        f"WHERE {' AND '.join([*clauses, _NOT_CANCELLED])} GROUP BY o.id",
        params,
    ).fetchall()

    now = {"revenue": 0.0, "orders": 0, "units": 0, "buyers": set()}
    before = {"revenue": 0.0, "orders": 0, "units": 0, "buyers": set()}
    by_buyer, by_seller = {}, {}
    for row in rows:
        local = timeutil.to_local(row["created_at"], tz)
        if not local:
            continue
        day = local.date()
        if start <= day <= end:
            bucket_totals = now
        elif before_start <= day <= before_end:
            bucket_totals = before
        else:
            continue
        total = float(row["total"] or 0)
        bucket_totals["revenue"] += total
        bucket_totals["orders"] += 1
        bucket_totals["units"] += int(row["units"] or 0)
        bucket_totals["buyers"].add(row["customer_id"])
        if bucket_totals is before:
            continue
        for bucket in buckets:
            if bucket["start"] <= day <= bucket["end"]:
                bucket["revenue"] += total
                bucket["orders"] += 1
                bucket["units"] += int(row["units"] or 0)
                break
        buyer = by_buyer.setdefault(row["customer_id"], {"revenue": 0.0, "orders": 0})
        buyer["revenue"] += total
        buyer["orders"] += 1
        seller = by_seller.setdefault(row["seller"], {"revenue": 0.0, "orders": 0, "buyers": set()})
        seller["revenue"] += total
        seller["orders"] += 1
        seller["buyers"].add(row["customer_id"])

    # Chart scale
    peak = max((bucket["revenue"] for bucket in buckets), default=0)
    ticks = _axis_ticks(peak)
    top = ticks[-1]
    peak_index = None
    for index, bucket in enumerate(buckets):
        bucket["height"] = round(bucket["revenue"] / top * 100, 2) if top else 0
        if peak > 0 and bucket["revenue"] == peak and peak_index is None:
            peak_index = index
    axis = [{"label": _axis_label(value, top), "position": round(value / top * 100, 2)} for value in ticks]

    # Buyers: names, first-ever orders and who has gone quiet
    customers = {
        row["id"]: row for row in conn.execute("SELECT id, name, city FROM customers").fetchall()
    }
    history = conn.execute(
        "SELECT o.customer_id, MIN(o.created_at) AS first_at, MAX(o.created_at) AS last_at, "
        "COUNT(DISTINCT o.id) AS orders, COALESCE(SUM(oi.qty * oi.price_snapshot), 0) AS revenue "
        "FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id "
        f"WHERE {_NOT_CANCELLED} GROUP BY o.customer_id"
    ).fetchall()
    first_time = 0
    quiet = []
    for row in history:
        first = timeutil.to_local(row["first_at"], tz)
        last = timeutil.to_local(row["last_at"], tz)
        if first and start <= first.date() <= end:
            first_time += 1
        customer = customers.get(row["customer_id"])
        if customer and last:
            days_quiet = (today - last.date()).days
            if days_quiet >= QUIET_AFTER_DAYS:
                quiet.append({
                    "id": customer["id"],
                    "name": split_customer_code(customer["name"])[1],
                    "city": customer["city"] or "",
                    "last_at": row["last_at"],
                    "days": days_quiet,
                    "orders": row["orders"],
                    "revenue": row["revenue"] or 0,
                })
    quiet.sort(key=lambda item: (-item["revenue"], -item["days"]))
    ordered_ever = {row["customer_id"] for row in history}
    never_ordered = sum(1 for customer_id in customers if customer_id not in ordered_ever)

    revenue = now["revenue"]

    def share(value):
        return round(value / revenue * 100, 1) if revenue else 0

    top_buyers = []
    for customer_id, totals in sorted(by_buyer.items(), key=lambda item: -item[1]["revenue"])[:8]:
        customer = customers.get(customer_id)
        top_buyers.append({
            "id": customer["id"] if customer else None,
            "name": split_customer_code(customer["name"])[1] if customer else "Buyer no longer in the app",
            "city": (customer["city"] or "") if customer else "",
            "revenue": totals["revenue"],
            "orders": totals["orders"],
            "share": share(totals["revenue"]),
        })

    period_clauses, period_params = created_between("o.created_at", start, end)
    period_where = " AND ".join([*period_clauses, _NOT_CANCELLED])
    top_products = [
        {
            "sku": row["sku"],
            "title": row["title"],
            "units": row["units"] or 0,
            "orders": row["orders"],
            "revenue": row["revenue"] or 0,
            "share": share(row["revenue"] or 0),
        }
        for row in conn.execute(
            "SELECT oi.sku, MAX(oi.title_snapshot) AS title, SUM(oi.qty) AS units, "
            "SUM(oi.qty * oi.price_snapshot) AS revenue, COUNT(DISTINCT o.id) AS orders "
            "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
            f"WHERE {period_where} GROUP BY oi.sku ORDER BY revenue DESC, units DESC LIMIT 8",
            period_params,
        ).fetchall()
    ]
    category_rows = conn.execute(
        "SELECT COALESCE(NULLIF(TRIM(p.category), ''), 'No category') AS category, "
        "SUM(oi.qty) AS units, SUM(oi.qty * oi.price_snapshot) AS revenue "
        "FROM order_items oi JOIN orders o ON o.id = oi.order_id "
        "LEFT JOIN products p ON p.sku = oi.sku "
        f"WHERE {period_where} GROUP BY 1 ORDER BY revenue DESC",
        period_params,
    ).fetchall()
    categories = [
        {"name": row["category"], "units": row["units"] or 0, "revenue": row["revenue"] or 0,
         "share": share(row["revenue"] or 0)}
        for row in category_rows[:6]
    ]
    if len(category_rows) > 6:
        rest = category_rows[6:]
        rest_revenue = sum(row["revenue"] or 0 for row in rest)
        categories.append({
            "name": f"{len(rest)} other categories",
            "units": sum(row["units"] or 0 for row in rest),
            "revenue": rest_revenue,
            "share": share(rest_revenue),
        })

    # Salesmen: everyone who sells, including those with nothing in the period
    salesmen = [
        {
            "name": name or "Not recorded",
            "orders": totals["orders"],
            "buyers": len(totals["buyers"]),
            "revenue": totals["revenue"],
            "average": totals["revenue"] / totals["orders"] if totals["orders"] else 0,
            "share": share(totals["revenue"]),
        }
        for name, totals in by_seller.items()
    ]
    for row in conn.execute("SELECT name FROM users WHERE role = 'user'").fetchall():
        if row["name"] not in by_seller:
            salesmen.append({"name": row["name"], "orders": 0, "buyers": 0, "revenue": 0.0,
                             "average": 0, "share": 0})
    salesmen.sort(key=lambda item: (-item["revenue"], item["name"].lower()))

    def average(totals):
        return totals["revenue"] / totals["orders"] if totals["orders"] else 0

    kpis = [
        {"label": "Sales", "kind": "money", "value": revenue,
         "change": _change(revenue, before["revenue"]), "before": before["revenue"],
         "note": f"{now['units']:,} unit{'' if now['units'] == 1 else 's'}"},
        {"label": "Orders", "kind": "count", "value": now["orders"],
         "change": _change(now["orders"], before["orders"]), "before": before["orders"], "note": ""},
        {"label": "Average order", "kind": "money", "value": average(now),
         "change": _change(average(now), average(before)), "before": average(before), "note": ""},
        {"label": "Buyers who ordered", "kind": "count", "value": len(now["buyers"]),
         "change": _change(len(now["buyers"]), len(before["buyers"])), "before": len(before["buyers"]),
         "note": f"{first_time} for the first time" if first_time else ""},
    ]
    period_label = dict(INSIGHT_PERIODS)[key]
    return {
        "period": key,
        "period_label": period_label,
        "periods": INSIGHT_PERIODS,
        "range_label": _range_label(start, end),
        "versus": versus,
        "kpis": kpis,
        "unit": unit,
        "buckets": buckets,
        "axis": axis,
        "peak_index": peak_index,
        "has_sales": now["orders"] > 0,
        "top_products": top_products,
        "top_buyers": top_buyers,
        "categories": categories,
        "salesmen": salesmen,
        "quiet_buyers": quiet[:6],
        "quiet_total": len(quiet),
        "quiet_after_days": QUIET_AFTER_DAYS,
        "never_ordered": never_ordered,
    }


@app.route("/admin", methods=["GET", "POST"])
def admin():
    admin_guard = require_admin()
    if admin_guard:
        return admin_guard
    message = None
    warning = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "upload_catalogue":
            file = request.files.get("catalogue_csv")
            upload_mode = request.form.get("upload_mode", "replace")
            if not file:
                warning = "Please upload a CSV or Excel file."
            else:
                rows, warning = load_catalog_rows(file)
                if not warning:
                    required_columns = {"sku", "title", "price"}
                    missing_columns = required_columns - set(
                        rows[0].keys() if rows else []
                    )
                    if missing_columns:
                        warning = (
                            "Missing required columns: "
                            + ", ".join(sorted(missing_columns))
                        )
                        rows = []
                if not warning:
                    with get_db() as conn:
                        inserted = 0
                        updated = 0
                        skipped = 0
                        replaced_count = 0
                        if upload_mode == "replace":
                            replaced_count = conn.execute(
                                "SELECT COUNT(*) FROM products"
                            ).fetchone()[0]
                            log_audit(
                                conn,
                                "catalogue_replace_delete",
                                "products",
                                {
                                    "products_deleted": replaced_count,
                                    "note": "Full catalogue replace - all products not in the "
                                    "uploaded file were removed.",
                                },
                            )
                            conn.execute("DELETE FROM products")
                        for row in rows:
                            sku = row.get("sku", "").strip()
                            if not sku:
                                skipped += 1
                                continue
                            existing = conn.execute(
                                "SELECT 1 FROM products WHERE sku = ?",
                                (sku,),
                            ).fetchone()
                            title = row.get("title", "").strip()
                            price = parse_float(row.get("price", 0))
                            price_cash = parse_float(
                                row.get("cash_price", row.get("price_cash", price)),
                                default=price,
                            )
                            price_credit = parse_float(
                                row.get("credit_price", row.get("price_credit", price)),
                                default=price,
                            )
                            category = row.get("category", "").strip()
                            subcategory = row.get("subcategory", "").strip()
                            sub_subcategory = row.get("sub_subcategory", "").strip()
                            mfr_no = row.get("mfr_no", "").strip()
                            sort_order = parse_int(row.get("sort_order", ""))
                            image_url = row.get("image_url", "").strip()
                            image_url_1 = row.get("image_url_1", "").strip()
                            image_url_2 = row.get("image_url_2", "").strip()
                            image_url_3 = row.get("image_url_3", "").strip()
                            image_url_4 = row.get("image_url_4", "").strip()
                            conn.execute(
                                "INSERT INTO products (sku, title, price, price_cash, price_credit, category, subcategory, sub_subcategory, mfr_no, sort_order, image_url, image_url_1, image_url_2, image_url_3, image_url_4, is_active) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1) "
                                "ON CONFLICT(sku) DO UPDATE SET "
                                "title = excluded.title, price = excluded.price, price_cash = excluded.price_cash, "
                                "price_credit = excluded.price_credit, category = excluded.category, "
                                "subcategory = excluded.subcategory, sub_subcategory = excluded.sub_subcategory, "
                                "mfr_no = excluded.mfr_no, sort_order = excluded.sort_order, image_url = excluded.image_url, "
                                "image_url_1 = excluded.image_url_1, image_url_2 = excluded.image_url_2, "
                                "image_url_3 = excluded.image_url_3, image_url_4 = excluded.image_url_4, is_active = 1",
                                (
                                    sku,
                                    title,
                                    price_credit,
                                    price_cash,
                                    price_credit,
                                    category,
                                    subcategory,
                                    sub_subcategory,
                                    mfr_no,
                                    sort_order,
                                    image_url,
                                    image_url_1,
                                    image_url_2,
                                    image_url_3,
                                    image_url_4,
                                ),
                            )
                            if existing:
                                updated += 1
                            else:
                                inserted += 1

                            category_image = row.get("category_image_url", "").strip()
                            if category:
                                conn.execute(
                                    "INSERT INTO categories (name, image_url) VALUES (?, ?) "
                                    "ON CONFLICT(name) DO UPDATE SET image_url = COALESCE(excluded.image_url, categories.image_url)",
                                    (category, category_image or None),
                                )

                            subcategory_image = row.get("subcategory_image_url", "").strip()
                            if subcategory:
                                conn.execute(
                                    "INSERT INTO subcategories (name, category_name, image_url) VALUES (?, ?, ?) "
                                    "ON CONFLICT(name) DO UPDATE SET category_name = excluded.category_name, "
                                    "image_url = COALESCE(excluded.image_url, subcategories.image_url)",
                                    (subcategory, category or None, subcategory_image or None),
                                )
                            sub_subcategory_image = row.get(
                                "sub_subcategory_image_url", ""
                            ).strip()
                            if sub_subcategory:
                                conn.execute(
                                    "INSERT INTO sub_subcategories (name, subcategory_name, image_url) VALUES (?, ?, ?) "
                                    "ON CONFLICT(name) DO UPDATE SET subcategory_name = excluded.subcategory_name, "
                                    "image_url = COALESCE(excluded.image_url, sub_subcategories.image_url)",
                                    (
                                        sub_subcategory,
                                        subcategory or None,
                                        sub_subcategory_image or None,
                                    ),
                                )
                        conn.commit()
                        log_audit(
                            conn,
                            "catalogue_upload",
                            "products",
                            {
                                "mode": upload_mode,
                                "processed": len(rows),
                                "inserted": inserted,
                                "updated": updated,
                                "skipped": skipped,
                            },
                        )
                        conn.commit()
                if not warning:
                    message = (
                        f"Processed {len(rows)} rows. Inserted {inserted}, updated {updated}, skipped {skipped}."
                    )
        elif action == "sync_stock":
            success, msg = google_sheets.sync_stock_from_sheet()
            if success:
                message = msg
                with get_db() as conn:
                    log_audit(conn, "sync_stock", "stock", {"status": "success"})
                    conn.commit()
            else:
                warning = msg
        elif action == "refresh_pictures":
            next_version = image_version() + 1
            set_setting("image_version", str(next_version))
            settings_registry.invalidate()
            with get_db() as conn:
                log_audit(conn, "pictures_refreshed", "settings", {"image_version": next_version})
                conn.commit()
            message = "Pictures will be fetched again from their original addresses over the next few minutes."
        elif action == "backup_now":
            try:
                path = backups.create_backup(local_now().strftime("%Y-%m-%d"))
                with get_db() as conn:
                    log_audit(conn, "backup_created", "backups", {"file": os.path.basename(path)})
                    conn.commit()
                message = "Backup saved."
            except Exception as exc:  # noqa: BLE001
                warning = f"Backup failed: {exc}"
        elif action == "retry_exports":
            success, msg = google_sheets.retry_failed_exports()
            if success:
                message = msg
                with get_db() as conn:
                    log_audit(conn, "retry_exports", "orders", {"status": "success"})
                    conn.commit()
            else:
                warning = msg
        elif action == "add_category_image":
            category_name = request.form.get("category_name", "").strip()
            image_url = request.form.get("category_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("category_image_file"), "category")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif category_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO categories (name, image_url) VALUES (?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET image_url = excluded.image_url",
                        (category_name, image_url),
                    )
                    conn.commit()
                message = "Category image updated."
            else:
                warning = "Category name and image URL are required."
        elif action == "add_subcategory_image":
            subcategory_name = request.form.get("subcategory_name", "").strip()
            category_name = request.form.get("subcategory_category", "").strip()
            image_url = request.form.get("subcategory_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("subcategory_image_file"), "subcategory")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif subcategory_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO subcategories (name, category_name, image_url) VALUES (?, ?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET category_name = excluded.category_name, image_url = excluded.image_url",
                        (subcategory_name, category_name or None, image_url),
                    )
                    conn.commit()
                message = "Subcategory image updated."
            else:
                warning = "Subcategory name and image URL are required."
        elif action == "add_sub_subcategory_image":
            sub_subcategory_name = request.form.get("sub_subcategory_name", "").strip()
            parent_subcategory = request.form.get("sub_subcategory_parent", "").strip()
            image_url = request.form.get("sub_subcategory_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("sub_subcategory_image_file"), "type")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif sub_subcategory_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO sub_subcategories (name, subcategory_name, image_url) VALUES (?, ?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET subcategory_name = excluded.subcategory_name, image_url = excluded.image_url",
                        (sub_subcategory_name, parent_subcategory or None, image_url),
                    )
                    conn.commit()
                message = "Sub-subcategory image updated."
            else:
                warning = "Sub-subcategory name and image URL are required."
        elif action == "delete_category_image":
            category_name = request.form.get("category_name", "").strip()
            if category_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE categories SET image_url = NULL WHERE name = ?",
                        (category_name,),
                    )
                    conn.commit()
                message = "Category image removed."
            else:
                warning = "Category name is required."
        elif action == "delete_subcategory_image":
            subcategory_name = request.form.get("subcategory_name", "").strip()
            if subcategory_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE subcategories SET image_url = NULL WHERE name = ?",
                        (subcategory_name,),
                    )
                    conn.commit()
                message = "Subcategory image removed."
            else:
                warning = "Subcategory name is required."
        elif action == "delete_sub_subcategory_image":
            sub_subcategory_name = request.form.get("sub_subcategory_name", "").strip()
            if sub_subcategory_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE sub_subcategories SET image_url = NULL WHERE name = ?",
                        (sub_subcategory_name,),
                    )
                    conn.commit()
                message = "Sub-subcategory image removed."
            else:
                warning = "Sub-subcategory name is required."
        elif action == "add_customer":
            name = request.form.get("name", "").strip()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()
            phone_code = request.form.get("phone_code", "").strip()
            email = request.form.get("email", "").strip()
            longitude = request.form.get("longitude", "").strip()
            latitude = request.form.get("latitude", "").strip()
            city = request.form.get("city", "").strip()
            state = request.form.get("state", "").strip()
            country = request.form.get("country", "").strip()
            zip_code = request.form.get("zip_code", "").strip()
            buyer_group = request.form.get("buyer_group", "").strip()
            app_user = 1 if request.form.get("app_user") else 0
            priority_flag = request.form.get("priority_flag", "").strip()
            outstanding_balance = parse_float(request.form.get("outstanding_balance"))
            if not name:
                warning = "Customer name is required."
            elif not phone:
                warning = "Customer phone number is required."
            elif not address:
                warning = "Customer address is required."
            elif not city:
                warning = "Customer city is required."
            elif not country:
                warning = "Customer country is required."
            else:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO customers "
                        "(name, phone, address, created_at, last_visited_at, phone_code, email, longitude, latitude, "
                        "city, state, country, zip_code, buyer_group, app_user, priority_flag, outstanding_balance) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            name,
                            phone,
                            address,
                            now_iso(),
                            None,
                            phone_code,
                            email,
                            longitude,
                            latitude,
                            city,
                            state,
                            country,
                            zip_code,
                            buyer_group,
                            app_user,
                            priority_flag or None,
                            outstanding_balance,
                        ),
                    )
                    log_audit(
                        conn,
                        "customer_add",
                        "customers",
                        {"name": name, "phone": phone},
                    )
                    conn.commit()
                message = "Customer added."
        elif action == "update_customer":
            customer_id = request.form.get("customer_id")
            name = request.form.get("name", "").strip()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()
            phone_code = request.form.get("phone_code", "").strip()
            email = request.form.get("email", "").strip()
            longitude = request.form.get("longitude", "").strip()
            latitude = request.form.get("latitude", "").strip()
            city = request.form.get("city", "").strip()
            state = request.form.get("state", "").strip()
            country = request.form.get("country", "").strip()
            zip_code = request.form.get("zip_code", "").strip()
            buyer_group = request.form.get("buyer_group", "").strip()
            app_user = 1 if request.form.get("app_user") else 0
            priority_flag = request.form.get("priority_flag", "").strip()
            outstanding_balance = parse_float(request.form.get("outstanding_balance"))
            if not customer_id:
                warning = "Customer not found."
            elif not name:
                warning = "Customer name is required."
            elif not phone:
                warning = "Customer phone number is required."
            elif not address:
                warning = "Customer address is required."
            elif not city:
                warning = "Customer city is required."
            elif not country:
                warning = "Customer country is required."
            else:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE customers SET name = ?, phone = ?, address = ?, phone_code = ?, email = ?, "
                        "longitude = ?, latitude = ?, city = ?, state = ?, country = ?, zip_code = ?, "
                        "buyer_group = ?, app_user = ?, priority_flag = ?, outstanding_balance = ? "
                        "WHERE id = ?",
                        (
                            name,
                            phone,
                            address,
                            phone_code,
                            email,
                            longitude,
                            latitude,
                            city,
                            state,
                            country,
                            zip_code,
                            buyer_group,
                            app_user,
                            priority_flag or None,
                            outstanding_balance,
                            customer_id,
                        ),
                    )
                    log_audit(
                        conn,
                        "customer_update",
                        "customers",
                        {"customer_id": customer_id, "name": name},
                    )
                    conn.commit()
                message = "Customer updated."
        elif action == "delete_customer":
            customer_id = request.form.get("customer_id")
            if not customer_id:
                warning = "Customer not found."
            else:
                with get_db() as conn:
                    existing_customer = conn.execute(
                        "SELECT id, name FROM customers WHERE id = ?",
                        (customer_id,),
                    ).fetchone()
                    order_count = conn.execute(
                        "SELECT COUNT(*) FROM orders WHERE customer_id = ?", (customer_id,)
                    ).fetchone()[0]
                    if not existing_customer:
                        warning = "Customer not found."
                    elif order_count:
                        # Orders point at the buyer; deleting it would hide them
                        # from every list and report while their stock stays held.
                        warning = (
                            f"{existing_customer['name']} has {order_count} "
                            f"order{'' if order_count == 1 else 's'} and can't be deleted. "
                            "Set the buyer's priority to On hold instead."
                        )
                    else:
                        conn.execute("DELETE FROM drafts WHERE customer_id = ?", (customer_id,))
                        conn.execute(
                            "DELETE FROM customers WHERE id = ?",
                            (customer_id,),
                        )
                        log_audit(
                            conn,
                            "customer_delete",
                            "customers",
                            {"customer_id": customer_id, "name": existing_customer["name"]},
                        )
                        conn.commit()
                        message = "Customer deleted."
        elif action == "create_notification":
            title = request.form.get("notification_title", "").strip()
            message_body = request.form.get("notification_message", "").strip()
            audience_role = request.form.get("notification_role", "all").strip() or "all"
            priority = request.form.get("notification_priority", "info").strip() or "info"
            action_url = request.form.get("notification_action_url", "").strip()
            expires_at_raw = request.form.get("notification_expires_at", "").strip()
            # Typed in local time; stored (and compared) in UTC.
            expires_at = timeutil.local_input_to_utc_iso(expires_at_raw, app_tz())
            allowed_roles = {"all", "user", "warehouse", "admin"}
            allowed_priorities = {"info", "warning", "urgent"}
            if not title or not message_body:
                warning = "Notification title and message are required."
            elif audience_role not in allowed_roles:
                warning = "Invalid notification audience."
            elif priority not in allowed_priorities:
                warning = "Invalid notification priority."
            elif expires_at_raw and not expires_at:
                warning = "Invalid expiration date."
            else:
                with get_db() as conn:
                    create_notification(
                        conn,
                        title,
                        message_body,
                        audience_role=audience_role,
                        priority=priority,
                        action_url=action_url or None,
                        expires_at=expires_at,
                    )
                    log_audit(
                        conn,
                        "notification_created",
                        "notifications",
                        {
                            "title": title,
                            "audience_role": audience_role,
                            "priority": priority,
                        },
                    )
                    conn.commit()
                message = "Notification sent."
        elif action == "delete_notification":
            notification_id = request.form.get("notification_id", "").strip()
            if not notification_id.isdigit():
                warning = "Invalid notification id."
            else:
                with get_db() as conn:
                    conn.execute(
                        "DELETE FROM notification_reads WHERE notification_id = ?",
                        (notification_id,),
                    )
                    conn.execute(
                        "DELETE FROM notifications WHERE id = ?",
                        (notification_id,),
                    )
                    log_audit(
                        conn,
                        "notification_deleted",
                        "notifications",
                        {"notification_id": notification_id},
                    )
                    conn.commit()
                message = "Notification deleted."
        elif action == "add_user":
            name = request.form.get("user_name", "").strip()
            email = request.form.get("user_email", "").strip()
            phone = request.form.get("user_phone", "").strip()
            role = normalize_user_role(request.form.get("user_role"))
            password = request.form.get("user_password", "").strip()
            with get_db() as conn:
                name_taken = conn.execute(
                    "SELECT 1 FROM users WHERE LOWER(name) = ?", (name.lower(),)
                ).fetchone()
            if not name:
                warning = "User name is required."
            elif not email:
                warning = "User email is required."
            elif not password:
                warning = "User password is required."
            elif len(password) < MIN_PASSWORD_LENGTH:
                warning = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
            elif name_taken:
                # People sign in with their name, and orders record it.
                warning = f"There is already a user called {name}. Use a different name."
            else:
                if email and user_email_exists(email):
                    warning = "Email is already in use."
                else:
                    password_hash = generate_password_hash(password)
                    with get_db() as conn:
                        conn.execute(
                            "INSERT INTO users (name, email, phone, role, password, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (name, email, phone, role, password_hash, now_iso()),
                        )
                        log_audit(
                            conn,
                            "user_add",
                            "users",
                            {"name": name, "email": email, "role": role},
                        )
                        conn.commit()
                    message = "User added."
        elif action == "delete_user":
            user_id = request.form.get("user_id")
            current_user_name = session.get("user", {}).get("name")
            if not user_id:
                warning = "User not found."
            else:
                with get_db() as conn:
                    existing_user = conn.execute(
                        "SELECT id, name, role FROM users WHERE id = ?",
                        (user_id,),
                    ).fetchone()
                    if not existing_user:
                        warning = "User not found."
                    elif existing_user["name"] == current_user_name:
                        warning = "You cannot delete your own account."
                    elif existing_user["role"] == "admin":
                        warning = "Admin users cannot be deleted."
                    else:
                        conn.execute("DELETE FROM salesman_prices WHERE user_id = ?", (user_id,))
                        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
                        log_audit(
                            conn,
                            "user_delete",
                            "users",
                            {"user_id": user_id, "name": existing_user["name"]},
                        )
                        conn.commit()
                        message = "User deleted."
        elif action == "update_user_role":
            user_id = request.form.get("user_id")
            role = normalize_user_role(request.form.get("user_role"))
            if user_id:
                with get_db() as conn:
                    target = conn.execute(
                        "SELECT id, name, role FROM users WHERE id = ?", (user_id,)
                    ).fetchone()
                    admin_count = conn.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                    ).fetchone()[0]
                    if not target:
                        warning = "User not found."
                    elif target["role"] == "admin" and role != "admin" and admin_count <= 1:
                        warning = "This is the only admin. Make someone else an admin first."
                    else:
                        conn.execute(
                            "UPDATE users SET role = ? WHERE id = ?",
                            (role, user_id),
                        )
                        log_audit(
                            conn,
                            "user_role_update",
                            "users",
                            {"user_id": user_id, "name": target["name"], "role": role},
                        )
                        conn.commit()
                        message = "User role updated."
        elif action == "adjust_stock":
            sku = request.form.get("stock_sku", "").strip()
            qty_raw = request.form.get("stock_qty", "").strip()
            try:
                qty = int(qty_raw)
            except ValueError:
                qty = None
            if not sku or qty is None:
                warning = "Provide SKU and a valid quantity."
            else:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO stock (sku, stock_qty, last_synced_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(sku) DO UPDATE SET stock_qty = excluded.stock_qty, last_synced_at = excluded.last_synced_at",
                        (sku, qty, now_iso()),
                    )
                    log_audit(
                        conn,
                        "stock_adjust",
                        "stock",
                        {"sku": sku, "stock_qty": qty},
                    )
                    conn.commit()
                message = "Stock updated."
        elif action == "reset_user_password":
            user_id = request.form.get("user_id")
            new_password = request.form.get("new_password", "").strip()
            if not user_id or not new_password:
                warning = "User and new password are required."
            elif len(new_password) < MIN_PASSWORD_LENGTH:
                warning = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
            else:
                new_hash = generate_password_hash(new_password)
                with get_db() as conn:
                    conn.execute(
                        "UPDATE users SET password = ? WHERE id = ?",
                        (new_hash, user_id),
                    )
                    log_audit(
                        conn,
                        "user_password_reset",
                        "users",
                        {"user_id": user_id},
                    )
                    conn.commit()
                if str(user_id) == str(session.get("user", {}).get("id")):
                    # Your own password: stay signed in on this device.
                    session["user"]["pw"] = password_stamp(new_hash)
                    session.modified = True
                message = "Password reset. That user is signed out everywhere and must use the new password."
        elif action == "save_settings":
            form = request.form.to_dict()
            logo_url, logo_error = save_uploaded_image(request.files.get("brand_logo_file"), "logo")
            if logo_url:
                form["brand_logo_url"] = logo_url
            elif form.get("brand_logo_remove"):
                form["brand_logo_url"] = ""
            changes, errors = settings_registry.save_from_form(form)
            if logo_error:
                errors.append(logo_error)
            with get_db() as conn:
                log_audit(conn, "settings_update", "settings", {
                    key: (value if len(value) <= 120 else value[:117] + "...")
                    for key, value in changes.items()
                })
                conn.commit()
            if errors:
                warning = "Some settings were not saved: " + " ".join(errors)
            message = "Settings saved." if changes or not errors else None
        elif action == "set_salesman_price":
            user_id = parse_int(request.form.get("pricing_user_id"))
            sku = request.form.get("pricing_sku", "").strip()
            price = parse_float(request.form.get("pricing_price"), default=None)
            if not user_id or not sku or price is None or price < 0:
                warning = "Salesman, SKU, and a valid price are required."
            else:
                with get_db() as conn:
                    user_exists = conn.execute(
                        "SELECT 1 FROM users WHERE id = ?", (user_id,)
                    ).fetchone()
                    product_exists = conn.execute(
                        "SELECT 1 FROM products WHERE sku = ?", (sku,)
                    ).fetchone()
                    if not user_exists or not product_exists:
                        warning = "Unknown salesman or SKU."
                    else:
                        conn.execute(
                            "INSERT INTO salesman_prices (user_id, sku, price, updated_at) VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(user_id, sku) DO UPDATE SET price = excluded.price, updated_at = excluded.updated_at",
                            (user_id, sku, price, now_iso()),
                        )
                        log_audit(
                            conn,
                            "salesman_price_set",
                            "salesman_prices",
                            {"user_id": user_id, "sku": sku, "price": price},
                        )
                        conn.commit()
                        message = "Salesman price saved."
        elif action == "clear_salesman_price":
            user_id = parse_int(request.form.get("pricing_user_id"))
            sku = request.form.get("pricing_sku", "").strip()
            if user_id and sku:
                with get_db() as conn:
                    conn.execute(
                        "DELETE FROM salesman_prices WHERE user_id = ? AND sku = ?",
                        (user_id, sku),
                    )
                    log_audit(
                        conn,
                        "salesman_price_cleared",
                        "salesman_prices",
                        {"user_id": user_id, "sku": sku},
                    )
                    conn.commit()
                message = "Salesman price override removed."
        elif action == "toggle_product_visibility":
            sku = request.form.get("sku", "").strip()
            is_active = request.form.get("is_active", "0")
            if sku:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE products SET is_active = ? WHERE sku = ?",
                        (1 if is_active == "1" else 0, sku),
                    )
                    log_audit(
                        conn,
                        "product_visibility",
                        "products",
                        {"sku": sku, "is_active": is_active},
                    )
                    conn.commit()
                message = "Product visibility updated."
        elif action == "bulk_delete_products":
            skus = sorted({s.strip() for s in request.form.getlist("skus") if s.strip()})
            if not skus:
                warning = "Select at least one product to delete."
            else:
                with get_db() as conn:
                    placeholders = ",".join("?" for _ in skus)
                    existing = conn.execute(
                        f"SELECT sku, title FROM products WHERE sku IN ({placeholders})",
                        skus,
                    ).fetchall()
                    if not existing:
                        warning = "None of the selected products were found."
                    else:
                        found_skus = [row["sku"] for row in existing]
                        fp = ",".join("?" for _ in found_skus)
                        log_audit(
                            conn,
                            "product_bulk_delete",
                            "products",
                            {
                                "count": len(found_skus),
                                "products": [
                                    {"sku": row["sku"], "title": row["title"]}
                                    for row in existing
                                ],
                            },
                        )
                        conn.execute(
                            f"DELETE FROM salesman_prices WHERE sku IN ({fp})", found_skus
                        )
                        conn.execute(
                            f"DELETE FROM reserved_stock WHERE sku IN ({fp})", found_skus
                        )
                        conn.execute(f"DELETE FROM stock WHERE sku IN ({fp})", found_skus)
                        conn.execute(f"DELETE FROM products WHERE sku IN ({fp})", found_skus)
                        conn.commit()
                        message = f"Deleted {len(found_skus)} product(s)."
        if action:
            invalidate_catalog_cache()
        # Post/redirect/get: refreshing the page never re-sends the form, and
        # the admin lands back on the section they were working in.
        if message:
            flash(message, "success")
        if warning:
            flash(warning, "error")
        return redirect(admin_return_url(action))

    creds_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    credentials_ok = bool(creds_path and os.path.exists(creds_path))

    product_query = request.args.get("q", "").strip()
    product_limit = request.args.get("limit", "50").strip()
    product_page = request.args.get("page", "1").strip()
    try:
        product_limit_value = min(max(int(product_limit), 10), 200)
    except ValueError:
        product_limit_value = 50
    try:
        product_page_value = max(int(product_page), 1)
    except ValueError:
        product_page_value = 1
    product_offset = (product_page_value - 1) * product_limit_value

    pricing_salesman_id = parse_int(request.args.get("salesman_id"))
    pricing_query = request.args.get("psq", "").strip()
    pricing_limit = request.args.get("pslimit", "25").strip()
    pricing_page = request.args.get("pspage", "1").strip()
    try:
        pricing_limit_value = min(max(int(pricing_limit), 10), 100)
    except ValueError:
        pricing_limit_value = 25
    try:
        pricing_page_value = max(int(pricing_page), 1)
    except ValueError:
        pricing_page_value = 1
    pricing_offset = (pricing_page_value - 1) * pricing_limit_value

    with get_db() as conn:
        categories = conn.execute("SELECT name, image_url FROM categories ORDER BY name").fetchall()
        subcategories = conn.execute(
            "SELECT name, category_name, image_url FROM subcategories ORDER BY name"
        ).fetchall()
        sub_subcategories = conn.execute(
            "SELECT name, subcategory_name, image_url FROM sub_subcategories ORDER BY name"
        ).fetchall()
        admin_customers = conn.execute(
            "SELECT id, name, phone, address, phone_code, email, longitude, latitude, "
            "city, state, country, zip_code, buyer_group, app_user, priority_flag, outstanding_balance "
            "FROM customers ORDER BY name"
        ).fetchall()
        users = conn.execute("SELECT * FROM users ORDER BY created_at DESC").fetchall()
        salesmen = conn.execute("SELECT id, name, role FROM users ORDER BY name").fetchall()
        if not pricing_salesman_id and salesmen:
            pricing_salesman_id = salesmen[0]["id"]

        pricing_where = "WHERE p.title LIKE ? OR p.sku LIKE ?" if pricing_query else ""
        pricing_params = [f"%{pricing_query}%", f"%{pricing_query}%"] if pricing_query else []
        pricing_total = conn.execute(
            f"SELECT COUNT(*) AS total FROM products p {pricing_where}",
            pricing_params,
        ).fetchone()["total"]
        pricing_products = conn.execute(
            "SELECT p.sku, p.title, p.price, p.price_credit, sp.price AS override_price "
            "FROM products p "
            "LEFT JOIN salesman_prices sp ON sp.sku = p.sku AND sp.user_id = ? "
            f"{pricing_where} "
            "ORDER BY p.title LIMIT ? OFFSET ?",
            (pricing_salesman_id, *pricing_params, pricing_limit_value, pricing_offset),
        ).fetchall()
        pricing_override_count = 0
        if pricing_salesman_id:
            pricing_override_count = conn.execute(
                "SELECT COUNT(*) AS total FROM salesman_prices WHERE user_id = ?",
                (pricing_salesman_id,),
            ).fetchone()["total"]

        product_params = []
        product_where = ""
        if product_query:
            product_where = "WHERE title LIKE ? OR sku LIKE ?"
            like_query = f"%{product_query}%"
            product_params.extend([like_query, like_query])
        total_products = conn.execute(
            f"SELECT COUNT(*) AS total FROM products {product_where}",
            product_params,
        ).fetchone()["total"]
        products = conn.execute(
            "SELECT sku, title, is_active, "
            "COALESCE(image_url, image_url_1, image_url_2, image_url_3, image_url_4) AS image_url "
            f"FROM products {product_where} ORDER BY title LIMIT ? OFFSET ?",
            (*product_params, product_limit_value, product_offset),
        ).fetchall()
        _month_sql, _month_params = created_this_month("o.created_at")
        insights = build_insights(conn, request.args.get("period", ""))
        audit_logs = conn.execute(
            "SELECT actor, action, entity, details, created_at FROM audit_logs "
            "ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
        admin_notifications = conn.execute(
            "SELECT id, title, message, audience_role, priority, action_url, expires_at, created_at "
            "FROM notifications ORDER BY created_at DESC LIMIT 50"
        ).fetchall()

        # --- Overview figures ---------------------------------------------
        product_counts = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN is_active = 1 THEN 0 ELSE 1 END) AS hidden, "
            "SUM(CASE WHEN is_active = 1 AND COALESCE(image_url, image_url_1, image_url_2, image_url_3, image_url_4, '') = '' "
            "THEN 1 ELSE 0 END) AS no_photo "
            "FROM products"
        ).fetchone()
        orders_month = conn.execute(
            "SELECT COUNT(DISTINCT o.id) AS orders, COALESCE(SUM(oi.qty * oi.price_snapshot), 0) AS revenue "
            f"FROM orders o LEFT JOIN order_items oi ON oi.order_id = o.id WHERE {_month_sql} AND {_NOT_CANCELLED}",
            _month_params,
        ).fetchone()
        failed_exports = conn.execute(
            "SELECT COUNT(*) AS total FROM orders WHERE export_status = 'export_failed'"
        ).fetchone()["total"]
        last_stock_sync = conn.execute("SELECT MAX(last_synced_at) AS last FROM stock").fetchone()["last"]
        role_counts = {
            row["role"]: row["total"]
            for row in conn.execute("SELECT role, COUNT(*) AS total FROM users GROUP BY role").fetchall()
        }
        # Products per category / subcategory / type, for the Pictures section.
        level_counts = {"category": {}, "subcategory": {}, "type": {}}
        for row in conn.execute(
            "SELECT category, subcategory, sub_subcategory, COUNT(*) AS total FROM products "
            "WHERE is_active = 1 GROUP BY category, subcategory, sub_subcategory"
        ).fetchall():
            for level, name in (("category", row["category"]), ("subcategory", row["subcategory"]),
                                ("type", row["sub_subcategory"])):
                if name:
                    level_counts[level][name] = level_counts[level].get(name, 0) + row["total"]

    cfg = load_settings()
    catalog_data = get_cached_catalog_data()
    # Product photo each subcategory/type would fall back to (by name).
    sub_fallback = {}
    for key, photo in catalog_data["subcategory_photos"].items():
        sub_fallback.setdefault(key.split("||", 1)[1], photo)
    type_fallback = {}
    for key, photo in catalog_data["type_photos"].items():
        type_fallback.setdefault(key.split("||", 1)[1], photo)
    picture_stats = {
        "categories": (sum(1 for c in categories if c["image_url"]), len(categories)),
        "subcategories": (sum(1 for c in subcategories if c["image_url"]), len(subcategories)),
        "types": (sum(1 for c in sub_subcategories if c["image_url"]), len(sub_subcategories)),
    }
    backup_files = backups.list_backups()
    overview = {
        "backups_on": backups.enabled(),
        "backup_count": len(backup_files),
        "backup_last": backup_files[0]["modified"] if backup_files else None,
        "backup_size_mb": round(sum(item["size"] for item in backup_files) / (1024 * 1024), 1),
        "backup_folder": backups.backup_dir(),
        "backup_keep": backups.KEEP,
        "products_total": product_counts["total"] or 0,
        "products_hidden": product_counts["hidden"] or 0,
        "products_no_photo": product_counts["no_photo"] or 0,
        "buyers": len(admin_customers),
        "users": sum(role_counts.values()),
        "role_counts": role_counts,
        "orders_month": orders_month["orders"] or 0,
        "revenue_month": orders_month["revenue"] or 0,
        "failed_exports": failed_exports,
        "last_stock_sync": last_stock_sync,
        "credentials_ok": credentials_ok,
        "stock_sheet": bool(os.getenv("STOCK_SHEET_ID")),
        "orders_sheet": bool(os.getenv("ORDERS_SHEET_ID")),
    }
    setup_steps = [
        {"done": bool(cfg["company_name"] or cfg["company_address"]), "label": "Add company details for quotations",
         "href": "#settings/documents"},
        {"done": bool(cfg["brand_logo_url"]) or uses_builtin_logo(cfg), "label": "Upload your logo", "href": "#settings/brand"},
        {"done": picture_stats["categories"][0] >= picture_stats["categories"][1] > 0,
         "label": "Give every category a picture", "href": "#images"},
        {"done": credentials_ok, "label": "Connect Google Sheets (stock and orders)", "href": "#overview"},
    ]
    return render_template(
        "admin.html",
        accents=settings_registry.ACCENTS,
        timezone_options=timezone_options(),
        local_clock=local_now().strftime("%I:%M %p, %d %b").lstrip("0"),
        now_stamp=local_now().strftime("%Y%m%d"),
        categories=categories,
        subcategories=subcategories,
        sub_subcategories=sub_subcategories,
        level_counts=level_counts,
        sub_fallback=sub_fallback,
        type_fallback=type_fallback,
        picture_stats=picture_stats,
        picture_copies=images.stats(image_version()) if images.enabled() else None,
        overview=overview,
        setup_steps=setup_steps,
        admin_customers=admin_customers,
        users=users,
        products=products,
        product_query=product_query,
        product_limit=product_limit_value,
        product_page=product_page_value,
        product_total=total_products,
        product_has_more=total_products > (product_offset + product_limit_value),
        insights=insights,
        audit_logs=audit_logs,
        admin_notifications=admin_notifications,
        salesmen=salesmen,
        pricing_salesman_id=pricing_salesman_id,
        pricing_products=pricing_products,
        pricing_query=pricing_query,
        pricing_limit=pricing_limit_value,
        pricing_page=pricing_page_value,
        pricing_total=pricing_total,
        pricing_has_more=pricing_total > (pricing_offset + pricing_limit_value),
        pricing_override_count=pricing_override_count,
    )


@app.route("/admin/catalogue/download")
def download_catalogue():
    admin_guard = require_admin()
    if admin_guard:
        return admin_guard

    output = io.StringIO()
    writer = csv.writer(output)
    header = [
        "sku",
        "title",
        "price",
        "cash_price",
        "credit_price",
        "category",
        "subcategory",
        "sub_subcategory",
        "mfr_no",
        "sort_order",
        "image_url",
        "image_url_1",
        "image_url_2",
        "image_url_3",
        "image_url_4",
        "category_image_url",
        "subcategory_image_url",
        "sub_subcategory_image_url",
    ]
    writer.writerow(header)

    with get_db() as conn:
        category_images = {
            row["name"]: row["image_url"]
            for row in conn.execute("SELECT name, image_url FROM categories").fetchall()
        }
        subcategory_images = {
            row["name"]: row["image_url"]
            for row in conn.execute(
                "SELECT name, image_url FROM subcategories"
            ).fetchall()
        }
        sub_subcategory_images = {
            row["name"]: row["image_url"]
            for row in conn.execute(
                "SELECT name, image_url FROM sub_subcategories"
            ).fetchall()
        }
        products = conn.execute(
            "SELECT sku, title, price, price_cash, price_credit, category, "
            "subcategory, sub_subcategory, mfr_no, sort_order, image_url, "
            "image_url_1, image_url_2, image_url_3, image_url_4 "
            "FROM products ORDER BY COALESCE(sort_order, 999999), title"
        ).fetchall()

    for product in products:
        writer.writerow(
            [
                product["sku"],
                product["title"],
                product["price"],
                product["price_cash"],
                product["price_credit"],
                product["category"],
                product["subcategory"],
                product["sub_subcategory"],
                product["mfr_no"],
                product["sort_order"],
                product["image_url"],
                product["image_url_1"],
                product["image_url_2"],
                product["image_url_3"],
                product["image_url_4"],
                category_images.get(product["category"], ""),
                subcategory_images.get(product["subcategory"], ""),
                sub_subcategory_images.get(product["sub_subcategory"], ""),
            ]
        )

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=catalogue-current.csv"},
    )


@app.route("/admin/catalogue/sample")
def download_catalogue_sample():
    admin_guard = require_admin()
    if admin_guard:
        return admin_guard

    sample_path = os.path.join(os.path.dirname(__file__), "sample_data", "catalogue_sample.csv")
    return send_file(sample_path, as_attachment=True)


@app.route("/admin/items", methods=["GET", "POST"])
def admin_items():
    admin_guard = require_admin()
    if admin_guard:
        return admin_guard

    message = None
    warning = None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save_item":
            sku = request.form.get("sku", "").strip()
            title = request.form.get("title", "").strip()
            if not sku or not title:
                warning = "SKU and title are required."
            else:
                price = float(request.form.get("price", 0) or 0)
                price_cash = float(request.form.get("price_cash", 0) or 0)
                price_credit = float(request.form.get("price_credit", 0) or 0)
                category = request.form.get("category", "").strip()
                subcategory = request.form.get("subcategory", "").strip()
                sub_subcategory = request.form.get("sub_subcategory", "").strip()
                mfr_no = request.form.get("mfr_no", "").strip()
                sort_order_raw = request.form.get("sort_order", "").strip()
                try:
                    sort_order = int(sort_order_raw) if sort_order_raw else None
                except ValueError:
                    sort_order = None
                image_url = request.form.get("image_url", "").strip()
                image_url_1 = request.form.get("image_url_1", "").strip()
                image_url_2 = request.form.get("image_url_2", "").strip()
                image_url_3 = request.form.get("image_url_3", "").strip()
                image_url_4 = request.form.get("image_url_4", "").strip()
                is_active = 1 if request.form.get("is_active") == "1" else 0
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO products (sku, title, price, price_cash, price_credit, category, "
                        "subcategory, sub_subcategory, mfr_no, sort_order, image_url, image_url_1, "
                        "image_url_2, image_url_3, image_url_4, is_active) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(sku) DO UPDATE SET "
                        "title = excluded.title, price = excluded.price, price_cash = excluded.price_cash, "
                        "price_credit = excluded.price_credit, category = excluded.category, "
                        "subcategory = excluded.subcategory, sub_subcategory = excluded.sub_subcategory, "
                        "mfr_no = excluded.mfr_no, sort_order = excluded.sort_order, image_url = excluded.image_url, "
                        "image_url_1 = excluded.image_url_1, image_url_2 = excluded.image_url_2, "
                        "image_url_3 = excluded.image_url_3, image_url_4 = excluded.image_url_4, "
                        "is_active = excluded.is_active",
                        (
                            sku,
                            title,
                            price,
                            price_cash,
                            price_credit,
                            category,
                            subcategory,
                            sub_subcategory,
                            mfr_no,
                            sort_order,
                            image_url,
                            image_url_1,
                            image_url_2,
                            image_url_3,
                            image_url_4,
                            is_active,
                        ),
                    )
                    conn.commit()
                message = "Item saved."
        elif action == "delete_item":
            sku = request.form.get("sku", "").strip()
            if not sku:
                warning = "SKU is required."
            else:
                with get_db() as conn:
                    conn.execute("UPDATE products SET is_active = 0 WHERE sku = ?", (sku,))
                    conn.commit()
                message = "Item hidden."
        elif action == "add_category_image":
            category_name = request.form.get("category_name", "").strip()
            image_url = request.form.get("category_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("category_image_file"), "category")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif category_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO categories (name, image_url) VALUES (?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET image_url = excluded.image_url",
                        (category_name, image_url),
                    )
                    log_audit(
                        conn,
                        "category_image_update",
                        "categories",
                        {"category": category_name},
                    )
                    conn.commit()
                message = "Category image updated."
            else:
                warning = "Category name and image URL are required."
        elif action == "delete_category_image":
            category_name = request.form.get("category_name", "").strip()
            if category_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE categories SET image_url = NULL WHERE name = ?",
                        (category_name,),
                    )
                    log_audit(
                        conn,
                        "category_image_delete",
                        "categories",
                        {"category": category_name},
                    )
                    conn.commit()
                message = "Category image removed."
            else:
                warning = "Category name is required."
        elif action == "add_subcategory_image":
            subcategory_name = request.form.get("subcategory_name", "").strip()
            category_name = request.form.get("subcategory_category", "").strip()
            image_url = request.form.get("subcategory_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("subcategory_image_file"), "subcategory")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif subcategory_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO subcategories (name, category_name, image_url) VALUES (?, ?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET category_name = excluded.category_name, image_url = excluded.image_url",
                        (subcategory_name, category_name or None, image_url),
                    )
                    log_audit(
                        conn,
                        "subcategory_image_update",
                        "subcategories",
                        {"subcategory": subcategory_name},
                    )
                    conn.commit()
                message = "Subcategory image updated."
            else:
                warning = "Subcategory name and image URL are required."
        elif action == "delete_subcategory_image":
            subcategory_name = request.form.get("subcategory_name", "").strip()
            if subcategory_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE subcategories SET image_url = NULL WHERE name = ?",
                        (subcategory_name,),
                    )
                    log_audit(
                        conn,
                        "subcategory_image_delete",
                        "subcategories",
                        {"subcategory": subcategory_name},
                    )
                    conn.commit()
                message = "Subcategory image removed."
            else:
                warning = "Subcategory name is required."
        elif action == "add_sub_subcategory_image":
            sub_subcategory_name = request.form.get("sub_subcategory_name", "").strip()
            parent_subcategory = request.form.get("sub_subcategory_parent", "").strip()
            image_url = request.form.get("sub_subcategory_image_url", "").strip()
            uploaded_url, upload_error = save_uploaded_image(request.files.get("sub_subcategory_image_file"), "type")
            image_url = uploaded_url or image_url
            if upload_error:
                warning = upload_error
            elif sub_subcategory_name and image_url:
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO sub_subcategories (name, subcategory_name, image_url) VALUES (?, ?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET subcategory_name = excluded.subcategory_name, image_url = excluded.image_url",
                        (sub_subcategory_name, parent_subcategory or None, image_url),
                    )
                    log_audit(
                        conn,
                        "sub_subcategory_image_update",
                        "sub_subcategories",
                        {"sub_subcategory": sub_subcategory_name},
                    )
                    conn.commit()
                message = "Sub-subcategory image updated."
            else:
                warning = "Sub-subcategory name and image URL are required."
        elif action == "delete_sub_subcategory_image":
            sub_subcategory_name = request.form.get("sub_subcategory_name", "").strip()
            if sub_subcategory_name:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE sub_subcategories SET image_url = NULL WHERE name = ?",
                        (sub_subcategory_name,),
                    )
                    log_audit(
                        conn,
                        "sub_subcategory_image_delete",
                        "sub_subcategories",
                        {"sub_subcategory": sub_subcategory_name},
                    )
                    conn.commit()
                message = "Sub-subcategory image removed."
            else:
                warning = "Sub-subcategory name is required."
        if action:
            invalidate_catalog_cache()

    product_query = request.args.get("q", "").strip()
    product_limit = request.args.get("limit", "25").strip()
    product_page = request.args.get("page", "1").strip()
    edit_sku = request.args.get("sku", "").strip()
    try:
        product_limit_value = min(max(int(product_limit), 10), 100)
    except ValueError:
        product_limit_value = 25
    try:
        product_page_value = max(int(product_page), 1)
    except ValueError:
        product_page_value = 1
    product_offset = (product_page_value - 1) * product_limit_value

    with get_db() as conn:
        categories = conn.execute(
            "SELECT name, MAX(image_url) AS image_url "
            "FROM ("
            "SELECT name, image_url FROM categories "
            "UNION ALL "
            "SELECT DISTINCT category AS name, NULL AS image_url FROM products WHERE category <> ''"
            ") taxonomy "
            "GROUP BY name ORDER BY name"
        ).fetchall()
        subcategories = conn.execute(
            "SELECT name, MAX(category_name) AS category_name, MAX(image_url) AS image_url "
            "FROM ("
            "SELECT name, category_name, image_url FROM subcategories "
            "UNION ALL "
            "SELECT DISTINCT p.subcategory AS name, p.category AS category_name, NULL AS image_url "
            "FROM products p WHERE p.subcategory <> ''"
            ") taxonomy "
            "GROUP BY name ORDER BY name"
        ).fetchall()
        sub_subcategories = conn.execute(
            "SELECT name, MAX(subcategory_name) AS subcategory_name, MAX(image_url) AS image_url "
            "FROM ("
            "SELECT name, subcategory_name, image_url FROM sub_subcategories "
            "UNION ALL "
            "SELECT DISTINCT p.sub_subcategory AS name, p.subcategory AS subcategory_name, NULL AS image_url "
            "FROM products p WHERE p.sub_subcategory <> ''"
            ") taxonomy "
            "GROUP BY name ORDER BY name"
        ).fetchall()
        product_params = []
        product_where = ""
        if product_query:
            product_where = "WHERE title LIKE ? OR sku LIKE ?"
            like_query = f"%{product_query}%"
            product_params.extend([like_query, like_query])
        total_products = conn.execute(
            f"SELECT COUNT(*) AS total FROM products {product_where}",
            product_params,
        ).fetchone()["total"]
        products = conn.execute(
            "SELECT sku, title, price, is_active, "
            "COALESCE(image_url, image_url_1, image_url_2, image_url_3, image_url_4) AS image_url "
            f"FROM products {product_where} ORDER BY title LIMIT ? OFFSET ?",
            (*product_params, product_limit_value, product_offset),
        ).fetchall()
        edit_product = None
        if edit_sku:
            edit_product = conn.execute(
                "SELECT * FROM products WHERE sku = ?",
                (edit_sku,),
            ).fetchone()

    return render_template(
        "admin_items.html",
        message=message,
        warning=warning,
        categories=categories,
        subcategories=subcategories,
        sub_subcategories=sub_subcategories,
        products=products,
        product_query=product_query,
        product_limit=product_limit_value,
        product_page=product_page_value,
        product_total=total_products,
        product_has_more=total_products > (product_offset + product_limit_value),
        edit_product=edit_product,
    )


@app.after_request
def set_cache_headers(response):
    """Files whose address changes with every update (?v=...) and uploaded
    pictures (unique names) never change, so phones can keep them."""
    if request.endpoint == "static" and response.status_code in (200, 304):
        if request.args.get("v") or request.path.startswith("/static/uploads/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(self), geolocation=(self), microphone=()"
    if request_is_https():
        # Once reached over https, browsers keep using https for this site.
        response.headers["Strict-Transport-Security"] = "max-age=15552000"
    return response


@app.errorhandler(404)
def not_found(e):
    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):
    return render_template("500.html"), 500


if __name__ == "__main__":
    init_db()
    port = int(os.getenv("PORT", 8000))
    debug = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)

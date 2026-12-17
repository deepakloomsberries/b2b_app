"""Business-local time.

Timestamps are stored the way they always were: naive UTC ISO strings
("2026-12-03T09:17:35.123456"). This module converts them for display and
turns local calendar days ("today", "this month", a date filter) into UTC
ranges for queries, using the time zone chosen in Admin > Settings.
"""
from datetime import date, datetime, timedelta, timezone

try:  # Python 3.9+; falls back to fixed offsets if the tz database is missing
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

DEFAULT_TIMEZONE = "Asia/Riyadh"

# name: (label, standard UTC offset in minutes, used only without a tz database)
TIMEZONES = {
    "Asia/Riyadh": ("Saudi Arabia (Riyadh)", 180),
    "Asia/Dubai": ("UAE (Dubai)", 240),
    "Asia/Kuwait": ("Kuwait", 180),
    "Asia/Qatar": ("Qatar", 180),
    "Asia/Bahrain": ("Bahrain", 180),
    "Asia/Muscat": ("Oman (Muscat)", 240),
    "Asia/Amman": ("Jordan (Amman)", 180),
    "Africa/Cairo": ("Egypt (Cairo)", 120),
    "Europe/Istanbul": ("Turkey (Istanbul)", 180),
    "Asia/Karachi": ("Pakistan (Karachi)", 300),
    "Asia/Kolkata": ("India", 330),
    "Asia/Dhaka": ("Bangladesh (Dhaka)", 360),
    "Europe/London": ("United Kingdom (London)", 0),
    "UTC": ("UTC", 0),
}

# Normalises a stored timestamp column for comparisons: both "…T…" (the app)
# and "… …" (SQLite's datetime('now')) become "YYYY-MM-DD HH:MM:SS".
SQL_TS = "REPLACE(SUBSTR({col}, 1, 19), 'T', ' ')"


def get_tz(name):
    if name not in TIMEZONES:
        name = DEFAULT_TIMEZONE
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - no tz database on this machine
            pass
    return timezone(timedelta(minutes=TIMEZONES[name][1]))


def parse_utc(value):
    """Stored text (or datetime) -> aware UTC datetime, or None."""
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1]
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_local(value, tz):
    parsed = parse_utc(value)
    return parsed.astimezone(tz) if parsed else None


def local_now(tz):
    return datetime.now(timezone.utc).astimezone(tz)


def sql_utc(moment):
    """Aware datetime -> 'YYYY-MM-DD HH:MM:SS' in UTC, to compare with SQL_TS."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_day(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


def day_start(day, tz):
    """Local midnight of `day` as an aware datetime."""
    return datetime(day.year, day.month, day.day, tzinfo=tz)


def utc_range(start_day, end_day, tz):
    """Local calendar days (inclusive) -> (start, end_exclusive) UTC strings.

    Either side may be empty/invalid, giving None for that bound.
    """
    start = _parse_day(start_day) if start_day else None
    end = _parse_day(end_day) if end_day else None
    start_sql = sql_utc(day_start(start, tz)) if start else None
    end_sql = sql_utc(day_start(end + timedelta(days=1), tz)) if end else None
    return start_sql, end_sql


def month_range(tz, moment=None):
    """(start, end_exclusive) UTC strings for the local month containing `moment`."""
    now = moment or local_now(tz)
    first = date(now.year, now.month, 1)
    next_first = date(now.year + (now.month // 12), (now.month % 12) + 1, 1)
    return sql_utc(day_start(first, tz)), sql_utc(day_start(next_first, tz))


def local_input_to_utc_iso(value, tz):
    """A <input type="datetime-local"> value (local wall time) -> naive UTC ISO."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None).isoformat()

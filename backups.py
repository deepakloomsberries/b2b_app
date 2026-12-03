"""Automatic database backups.

Once a day (on the first page view of the day) the app writes a consistent
snapshot of the SQLite database into a `backups` folder next to it and keeps
the most recent ones. Nothing has to be set up on the server; the snapshots
survive deploys because the folder is not part of the code.

To restore: stop the app, copy the chosen file over the database file, start
the app again.
"""
import os
import sqlite3
import threading
import time
from datetime import datetime

from db import get_db_path

KEEP = 14
PREFIX = "backup-"
_lock = threading.Lock()
_checked_day = None


def enabled():
    return os.getenv("AUTO_BACKUP", "on").strip().lower() not in {"off", "0", "false", "no"}


def backup_dir():
    return os.getenv("BACKUP_DIR") or os.path.join(os.path.dirname(os.path.abspath(get_db_path())), "backups")


def list_backups():
    """Newest first: [{'name', 'path', 'size', 'modified'}]."""
    folder = backup_dir()
    try:
        names = [n for n in os.listdir(folder) if n.startswith(PREFIX) and n.endswith(".db")]
    except OSError:
        return []
    items = []
    for name in names:
        path = os.path.join(folder, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        items.append({
            "name": name,
            "path": path,
            "size": stat.st_size,
            "modified": datetime.utcfromtimestamp(stat.st_mtime),
        })
    return sorted(items, key=lambda item: item["name"], reverse=True)


def create_backup(day_label):
    """Write a snapshot named for `day_label` (YYYY-MM-DD). Returns its path."""
    folder = backup_dir()
    os.makedirs(folder, exist_ok=True)
    stamp = datetime.utcnow().strftime("%H%M%S")
    final_path = os.path.join(folder, f"{PREFIX}{day_label}-{stamp}.db")
    temp_path = final_path + ".part"
    source = sqlite3.connect(get_db_path())
    try:
        target = sqlite3.connect(temp_path)
        try:
            # SQLite's online backup: a consistent copy even while orders are
            # being written.
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    os.replace(temp_path, final_path)
    _prune(folder)
    return final_path


def _prune(folder):
    backups = list_backups()
    for old in backups[KEEP:]:
        try:
            os.remove(old["path"])
        except OSError:
            pass
    # Leftovers from an interrupted backup or an old day's lock.
    cutoff = time.time() - 2 * 86400
    try:
        for name in os.listdir(folder):
            if name.endswith(".part") or name.startswith(".lock-"):
                path = os.path.join(folder, name)
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
    except OSError:
        pass


def _claim_day(day_label):
    """True for exactly one web worker per day (an exclusive lock file)."""
    folder = backup_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        handle = os.open(os.path.join(folder, f".lock-{day_label}"), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(handle)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def ensure_daily_backup(day_label, after=None):
    """Start today's backup in the background if nobody has made it yet.

    Cheap on every later call: the day is remembered in memory. `after` runs
    in the same background thread once the backup is written (housekeeping).
    """
    global _checked_day
    if not enabled() or _checked_day == day_label:
        return False
    with _lock:
        if _checked_day == day_label:
            return False
        _checked_day = day_label
    if any(item["name"].startswith(f"{PREFIX}{day_label}-") for item in list_backups()):
        return False
    if not _claim_day(day_label):
        return False

    def run():
        try:
            create_backup(day_label)
            if after:
                after()
        except Exception as exc:  # noqa: BLE001 - never break the app over a backup
            print(f"[backup] failed: {exc}", flush=True)

    threading.Thread(target=run, name="daily-backup", daemon=True).start()
    return True

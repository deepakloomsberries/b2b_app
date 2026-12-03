"""Phone-sized copies of catalogue pictures.

Product and category pictures are often full-size photos (1-5 MB each),
hosted on another site or uploaded from Admin. A phone showing a small card
does not need that, and downloading it again on every visit is what made the
catalogue slow to fill in on mobile data.

The app makes a small WebP copy of each picture once, keeps it in an
`image_cache` folder next to the database and serves it from /img/... with
headers that let phones keep it. Copies are made in the background: until a
copy is ready the browser is sent to the original picture, as before, so a
slow picture host never holds up a page.

Settings (environment, all optional):
  IMAGE_THUMBNAILS=off          serve original pictures only
  IMAGE_WARMUP=off              do not prepare copies ahead of time
  IMAGE_CACHE_DIR=/path         where copies are kept
  IMAGE_FETCH_ALLOW_PRIVATE=1   allow pictures on private network addresses
"""
import hashlib
import io
import ipaddress
import itertools
import os
import queue
import re
import shutil
import socket
import threading
import time
import urllib.request
from urllib.parse import quote, urlparse

try:
    import fcntl
except ImportError:  # pragma: no cover - not available on Windows
    fcntl = None

try:
    from PIL import Image, ImageOps

    try:
        from PIL import features as _features

        _WEBP = bool(_features.check("webp"))
    except Exception:  # noqa: BLE001
        _WEBP = False
    _LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    Image.MAX_IMAGE_PIXELS = 30_000_000  # refuse absurd images instead of exhausting memory
except ImportError:  # pragma: no cover - Pillow is installed with reportlab
    Image = None
    ImageOps = None
    _WEBP = False
    _LANCZOS = None

from db import get_db_path

SMALL = 480    # cards, lists and thumbnails (sharp on a 3x phone screen)
LARGE = 1200   # the big picture in product details
WIDTHS = (SMALL, LARGE)
EXTENSION = ".webp" if _WEBP else ".jpg"
MIMETYPE = "image/webp" if _WEBP else "image/jpeg"
MAX_SOURCE_BYTES = 20 * 1024 * 1024
FETCH_TIMEOUT = 12
RETRY_AFTER_FAILURE = 30 * 60
KEEP_DAYS = 120
_URL_SAFE = "!'()*"  # the characters JavaScript's encodeURIComponent leaves as they are
_HTTP_RE = re.compile(r"^https?://", re.IGNORECASE)
_OFF = {"off", "0", "false", "no"}
_ON = {"on", "1", "true", "yes"}


def _env_on(name, default="on"):
    return os.getenv(name, default).strip().lower() not in _OFF


def enabled():
    return Image is not None and _env_on("IMAGE_THUMBNAILS")


def warmup_enabled():
    return _env_on("IMAGE_WARMUP")


def cache_dir():
    return os.getenv("IMAGE_CACHE_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(get_db_path())), "image_cache"
    )


def is_proxyable(src):
    """Pictures the app can make copies of: its own files and web addresses."""
    return (
        isinstance(src, str)
        and 0 < len(src) <= 2048
        and (src.startswith("/static/") or bool(_HTTP_RE.match(src)))
    )


def thumb_url(src, width, version):
    """Address of the small copy of `src` (or `src` itself when copies are off)."""
    if not src or not enabled() or not is_proxyable(src):
        return src or ""
    return f"/img/{width}?v={version}&src={quote(src, safe=_URL_SAFE)}"


def cache_path(src, width, version):
    digest = hashlib.sha256(f"{width}|{src}".encode("utf-8")).hexdigest()
    return os.path.join(cache_dir(), f"v{version}", str(width), digest[:2], digest + EXTENSION)


def touch(path):
    """Mark a copy as still in use (at most once a day) so clean-up keeps it."""
    try:
        if time.time() - os.stat(path).st_mtime > 86400:
            os.utime(path)
    except OSError:
        pass


# ---- reading the original ----------------------------------------------------

def _read_local(src, static_root):
    relative = urlparse(src).path[len("/static/"):]
    root = os.path.realpath(static_root)
    path = os.path.realpath(os.path.join(root, relative))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        raise ValueError("not a file of the app")
    if os.path.getsize(path) > MAX_SOURCE_BYTES:
        raise ValueError("picture is too large")
    with open(path, "rb") as handle:
        return handle.read()


def _host_is_public(host):
    if os.getenv("IMAGE_FETCH_ALLOW_PRIVATE", "").strip().lower() in _ON:
        return True
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            return False
        if (
            address.is_private or address.is_loopback or address.is_link_local
            or address.is_reserved or address.is_multicast or address.is_unspecified
        ):
            return False
    return bool(infos)


class _PublicRedirectsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlparse(newurl)
        if target.scheme not in ("http", "https") or not _host_is_public(target.hostname):
            raise ValueError("picture address redirects somewhere the app will not follow")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_remote(url):
    if not _host_is_public(urlparse(url).hostname):
        raise ValueError("not a public web address")
    opener = urllib.request.build_opener(_PublicRedirectsOnly)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; OrderAppPictures/1.0)",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.5",
        },
    )
    with opener.open(request, timeout=FETCH_TIMEOUT) as response:
        data = response.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("picture is too large")
    return data


def read_source(src, static_root):
    return _read_local(src, static_root) if src.startswith("/static/") else _fetch_remote(src)


# ---- making the copy -----------------------------------------------------------

def make_thumbnail(data, width):
    """Picture bytes -> a copy at most `width` pixels wide (never enlarged)."""
    with Image.open(io.BytesIO(data)) as source:
        source.draft("RGB", (width, width))  # JPEG: decode at a smaller scale, much faster
        image = ImageOps.exif_transpose(source)
        image.thumbnail((width, width * 2), _LANCZOS, reducing_gap=3.0)
        has_alpha = image.mode in ("RGBA", "LA", "PA") or (
            image.mode == "P" and "transparency" in image.info
        )
        output = io.BytesIO()
        if _WEBP:
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.save(output, "WEBP", quality=80, method=4)
        else:  # pragma: no cover - Pillow builds without WebP are rare
            if has_alpha:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[3])
                image = background
            else:
                image = image.convert("RGB")
            image.save(output, "JPEG", quality=82, optimize=True, progressive=True)
    return output.getvalue()


_failed = {}
_failed_lock = threading.Lock()


def recently_failed(src, width, version):
    with _failed_lock:
        at = _failed.get((src, width, version))
    return at is not None and time.time() - at < RETRY_AFTER_FAILURE


def _claim(lock_path):
    for _ in range(2):
        try:
            os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            try:
                if time.time() - os.stat(lock_path).st_mtime < 120:
                    return False  # another worker is making this copy right now
                os.unlink(lock_path)  # left behind by a stopped worker
            except OSError:
                return False
        except OSError:
            return False
    return False


def build(src, width, version, static_root):
    """Make one copy. Returns True when the copy exists afterwards."""
    path = cache_path(src, width, version)
    if os.path.exists(path):
        return True
    if recently_failed(src, width, version):
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as exc:
        _log(f"cannot create {os.path.dirname(path)}: {exc}")
        return False
    lock_path = path + ".lock"
    if not _claim(lock_path):
        return False
    temp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        output = make_thumbnail(read_source(src, static_root), width)
        with open(temp, "wb") as handle:
            handle.write(output)
        os.replace(temp, path)
        return True
    except Exception as exc:  # noqa: BLE001 - a bad picture must never break anything
        with _failed_lock:
            _failed[(src, width, version)] = time.time()
        _log(f"could not make a {width}px copy of {src[:160]}: {exc}")
        return False
    finally:
        for leftover in (temp, lock_path):
            try:
                os.unlink(leftover)
            except OSError:
                pass


def _log(message):
    print(f"[pictures] {message}", flush=True)


# ---- background work -------------------------------------------------------------

_jobs = queue.PriorityQueue()
_queued = set()
_state_lock = threading.Lock()
_order = itertools.count()
_worker = None
_warm_key = None


def request_build(src, width, version, static_root):
    """Ask for a copy to be made soon, without waiting for it."""
    key = (src, width, version)
    with _state_lock:
        if key in _queued or recently_failed(*key):
            return
        _queued.add(key)
        _jobs.put((0, next(_order), key, static_root))
        _start_worker()


def _start_worker():
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_work, name="picture-copies", daemon=True)
        _worker.start()


def _work():
    while True:
        _, _, key, static_root = _jobs.get()
        try:
            build(*key, static_root)
        finally:
            with _state_lock:
                _queued.discard(key)
            _jobs.task_done()


def wait_until_idle(timeout=10.0):
    """For tests: wait until the copies asked for have been made."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _state_lock:
            if not _queued:
                return True
        time.sleep(0.02)
    return False


def ensure_warmup(catalog_version, current_version, list_sources, static_root):
    """Prepare copies of every picture in the background, once per catalogue change.

    Only one worker process does it at a time (a lock file decides); new
    pictures added meanwhile are still copied the first time they are shown.
    """
    global _warm_key
    if not enabled() or not warmup_enabled() or fcntl is None:
        return
    key = (catalog_version, current_version())
    with _state_lock:
        if _warm_key == key:
            return
        _warm_key = key
    threading.Thread(
        target=_warm, args=(current_version, list_sources, static_root),
        name="picture-warmup", daemon=True,
    ).start()


def _warm(current_version, list_sources, static_root):
    try:
        os.makedirs(cache_dir(), exist_ok=True)
        handle = open(os.path.join(cache_dir(), ".warmup.lock"), "w")
    except OSError as exc:
        _log(f"cannot prepare copies: {exc}")
        return
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another worker is already preparing them
        for _ in range(4):  # repeat while pictures keep changing underneath
            version = current_version()
            made = 0
            small, large = list_sources()
            for width, sources in ((SMALL, small), (LARGE, large)):
                for index, src in enumerate(sources):
                    if index % 25 == 0 and current_version() != version:
                        break  # "Refresh all pictures" was pressed: start over
                    if not is_proxyable(src) or os.path.exists(cache_path(src, width, version)):
                        continue
                    if build(src, width, version, static_root):
                        made += 1
                    time.sleep(0.02)  # leave the server room for real requests
            if not made and current_version() == version:
                break
    except Exception as exc:  # noqa: BLE001
        _log(f"preparing copies stopped: {exc}")
    finally:
        handle.close()


# ---- housekeeping and figures -------------------------------------------------------

def prune(current_version, keep_days=KEEP_DAYS):
    """Remove copies of an older "Refresh all pictures" round, copies nobody has
    looked at for `keep_days`, and leftovers of interrupted work."""
    root = cache_dir()
    if not os.path.isdir(root):
        return 0
    removed = 0
    keep = f"v{current_version}"
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if name.startswith("v") and name != keep and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    now = time.time()
    for folder, _, files in os.walk(os.path.join(root, keep)):
        for name in files:
            path = os.path.join(folder, name)
            try:
                age = now - os.stat(path).st_mtime
            except OSError:
                continue
            stale_work = name.endswith((".lock", ".tmp")) and age > 3600
            unused = name.endswith(EXTENSION) and age > keep_days * 86400
            if stale_work or unused:
                try:
                    os.unlink(path)
                    removed += 1
                except OSError:
                    pass
    return removed


def stats(version):
    """{'count', 'bytes'} of the copies ready for the current round."""
    count = size = 0
    for folder, _, files in os.walk(os.path.join(cache_dir(), f"v{version}")):
        for name in files:
            if name.endswith(EXTENSION):
                count += 1
                try:
                    size += os.path.getsize(os.path.join(folder, name))
                except OSError:
                    pass
    return {"count": count, "bytes": size}

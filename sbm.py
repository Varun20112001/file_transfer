# receive_chunked.py  (pip install flask)
import atexit, hashlib, hmac, mimetypes, os, re, json, shutil, socket, uuid, threading, zipfile, time, secrets, ctypes, warnings
import ipaddress
from datetime import datetime, timezone, timedelta
from io import BytesIO
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener
from flask import Flask, Response, abort, request, jsonify, render_template, send_file, stream_with_context, url_for, redirect, flash
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from flask_migrate import upgrade as migrate_upgrade
from flask_wtf import CSRFProtect
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import or_, func
from database import (db, migrate, User, AuditEvent, Favorite, AppSetting, Share,
                      ShareEntry, ShareAccessEvent, audit_buffer, start_audit_flush_worker)
from windows_clipboard import set_image_dib as set_windows_clipboard_image
from windows_clipboard import set_text as set_windows_clipboard_text

register_heif_opener()

SAVE_DIR = os.path.abspath(os.getenv("SBM_SAVE_DIR", "D:\\Documents\\transfer"))
MAX_ZIP_FILES = 100_000            # safety limits for zip extraction
MAX_ZIP_BYTES = 50 * 1024 ** 3     # 50 GB uncompressed
OUTGOING_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")

_clipboard_url_notifier = None
_clipboard_url_notifier_lock = threading.Lock()


def set_clipboard_url_notifier(callback):
    """Register the desktop launcher callback for successfully received URLs."""
    global _clipboard_url_notifier
    with _clipboard_url_notifier_lock:
        _clipboard_url_notifier = callback


def _classify_standalone_http_url(value):
    """Return (normalized URL, reason); never extract links from other text."""
    if not isinstance(value, str):
        return None, "not_text"
    candidate = value.strip()
    if not candidate:
        return None, "empty"
    if any(character.isspace() or ord(character) < 32 for character in candidate):
        return None, "contains_whitespace"
    try:
        parsed = urlparse(candidate)
        # Accessing .port also validates malformed port values.
        _ = parsed.port
        if parsed.scheme.lower() not in {"http", "https"}:
            return None, "not_http_url"
        if not parsed.hostname:
            return None, "missing_hostname"
        if parsed.username is not None or parsed.password is not None:
            return None, "credentials_not_allowed"
        return candidate, "standalone_http_url"
    except ValueError:
        return None, "malformed_url"


def _notify_clipboard_url(value, request_id):
    candidate_url, reason = _classify_standalone_http_url(value)
    if candidate_url is None:
        app.logger.info(
            "Clipboard request id=%s URL notification skipped reason=%s",
            request_id, reason,
        )
        return "skipped"
    with _clipboard_url_notifier_lock:
        callback = _clipboard_url_notifier
    if callback is None:
        app.logger.warning(
            "Clipboard request id=%s URL notification unavailable: no desktop notifier",
            request_id,
        )
        return "unavailable"
    try:
        callback(candidate_url, request_id)
        app.logger.info("Clipboard request id=%s URL notification queued", request_id)
        return "queued"
    except Exception:
        # A desktop popup is best-effort and must never fail clipboard delivery.
        app.logger.exception("Clipboard request id=%s could not queue URL notification", request_id)
        return "queue_error"


app = Flask(__name__,
             template_folder=os.path.join('templates'),
             static_folder=os.path.join('static'))
app.instance_path = os.path.abspath(os.getenv("SBM_INSTANCE_DIR", app.instance_path))
os.makedirs(app.instance_path, exist_ok=True)

# Upload staging and outgoing archives live with SBM's writable app data, not
# inside the user-selected destination. Destination changes therefore leave
# resumable chunks intact.
TRANSFER_STATE_DIR = os.path.join(app.instance_path, "transfer")
TMP_DIR = os.path.join(TRANSFER_STATE_DIR, "chunks")
DONE_FILE = os.path.join(TRANSFER_STATE_DIR, "done.json")
OUTGOING_DIR = os.path.join(TRANSFER_STATE_DIR, "outgoing")
LEGACY_TMP_DIR = os.path.join(SAVE_DIR, ".chunks")
os.makedirs(TMP_DIR, exist_ok=True)
os.makedirs(OUTGOING_DIR, exist_ok=True)


def cleanup_outgoing_archives():
    """Remove only archives owned by SBM's outbound-download feature."""
    try:
        entries = list(os.scandir(OUTGOING_DIR))
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(("sbm-download-", "sbm-share-")) and entry.name.endswith((".zip", ".tmp")):
            try:
                if entry.is_file(follow_symlinks=False):
                    os.remove(entry.path)
            except OSError:
                pass


cleanup_outgoing_archives()

def _load_secret_key():
    configured = os.getenv("SBM_SECRET_KEY")
    if configured:
        return configured
    key_path = os.path.join(app.instance_path, "secret.key")
    try:
        with open(key_path, "rb") as key_file:
            return key_file.read()
    except FileNotFoundError:
        key = secrets.token_bytes(32)
        with open(key_path, "wb") as key_file:
            key_file.write(key)
        return key

database_url = os.getenv("SBM_DATABASE_URL", "sqlite:///sbm.sqlite3")
if database_url.startswith("postgres://"):
    database_url = "postgresql+psycopg://" + database_url[len("postgres://"):]
elif database_url.startswith("postgresql://"):
    database_url = "postgresql+psycopg://" + database_url[len("postgresql://"):]
app.config.update(
    SECRET_KEY=_load_secret_key(),
    SQLALCHEMY_DATABASE_URI=database_url,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=False,  # SBM remains HTTP on a trusted local connection.
)
db.init_app(app)
migrate.init_app(app, db)
csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Sign in to browse and download files."
thumbnail_dir = os.path.join(app.instance_path, "thumbnails")
os.makedirs(thumbnail_dir, exist_ok=True)
THUMBNAIL_CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
THUMBNAIL_CLEANUP_INTERVAL_SECONDS = 24 * 60 * 60
download_tickets = {}
download_ticket_lock = threading.Lock()
public_share_tickets = {}
public_share_ticket_lock = threading.Lock()
setup_lock = threading.Lock()
ID_RE = re.compile(r"^[0-9a-f]{6,32}$")
# Allow unrelated uploads to assemble concurrently while preventing duplicate
# /complete requests for the same upload from racing each other.
complete_locks = tuple(threading.Lock() for _ in range(64))
destination_lock = threading.Lock()  # protects unique-name selection and final replace
done_lock = threading.Lock()       # protects done.json

# The phone remote-mouse feature injects only mouse input into this Windows
# process. A short lease and periodic cleanup release held buttons if the phone
# disconnects unexpectedly.
REMOTE_CONTROL_TIMEOUT_SECONDS = 12
remote_control_lock = threading.Lock()
active_remote_control = None
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120
MAX_CLIPBOARD_TEXT_BYTES = 256 * 1024
MAX_CLIPBOARD_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CLIPBOARD_IMAGE_PIXELS = 50_000_000
clipboard_rate_lock = threading.Lock()
clipboard_send_events = {}


def get_clipboard_api_key():
    """Return the persistent bearer key used by both clipboard endpoints."""
    configured = os.getenv("SBM_CLIPBOARD_API_KEY")
    if configured:
        return configured.strip()
    key_path = os.path.join(app.instance_path, "clipboard-api.key")
    try:
        with open(key_path, "r", encoding="ascii") as key_file:
            return key_file.read().strip()
    except FileNotFoundError:
        key = secrets.token_urlsafe(32)
        with open(key_path, "x", encoding="ascii") as key_file:
            key_file.write(key)
        return key


def _release_remote_buttons(control):
    if os.name != "nt" or not control:
        return
    user32 = ctypes.windll.user32
    for button in tuple(control.get("buttons", ())):
        user32.mouse_event(MOUSEEVENTF_LEFTUP if button == "left" else MOUSEEVENTF_RIGHTUP,
                           0, 0, 0, 0)
    control.get("buttons", set()).clear()


def _expire_remote_control(now=None):
    global active_remote_control
    now = time.monotonic() if now is None else now
    with remote_control_lock:
        if active_remote_control and now - active_remote_control["last_seen"] > REMOTE_CONTROL_TIMEOUT_SECONDS:
            _release_remote_buttons(active_remote_control)
            active_remote_control = None


def _stop_remote_control_for_user(user_id):
    global active_remote_control
    with remote_control_lock:
        if active_remote_control and active_remote_control["user_id"] == user_id:
            _release_remote_buttons(active_remote_control)
            active_remote_control = None


class RemoteControlCleanupWorker:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sbm-remote-control-cleaner", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.wait(2):
            _expire_remote_control()

    def shutdown(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
        global active_remote_control
        with remote_control_lock:
            _release_remote_buttons(active_remote_control)
            active_remote_control = None


def start_remote_control_cleanup_worker():
    worker = RemoteControlCleanupWorker()
    atexit.register(worker.shutdown)
    return worker


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None


@login_manager.unauthorized_handler
def unauthorized():
    if request.path.startswith("/api/"):
        return jsonify(error="authentication required", login=url_for("login", next=request.url)), 401
    return redirect(url_for("login", next=request.url))


def get_setup_token(create=True):
    token_path = os.path.join(app.instance_path, "setup.token")
    if os.path.exists(token_path):
        with open(token_path, "r", encoding="utf-8") as token_file:
            return token_file.read().strip()
    if not create:
        return None
    token = secrets.token_urlsafe(24)
    with open(token_path, "w", encoding="utf-8") as token_file:
        token_file.write(token)
    return token


def ensure_setup_token():
    if not User.query.filter_by(role="admin").first():
        token = get_setup_token()
        app.logger.warning("SBM first-admin setup token: %s", token)
        print(f"SBM first-admin setup token: {token}")
    else:
        try:
            os.remove(os.path.join(app.instance_path, "setup.token"))
        except OSError:
            pass


def is_admin():
    return current_user.is_authenticated and current_user.role == "admin"


def admin_required(view):
    from functools import wraps
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not is_admin():
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def safe_next_url(value):
    if not value:
        return url_for("index")
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or "\\" in value or any(ord(char) < 32 for char in value) or not value.startswith("/") or value.startswith("//"):
        return url_for("index")
    return value


def resolve_save_path(relative_path=""):
    """Resolve a browser-supplied path strictly inside the configured destination."""
    if not isinstance(relative_path, str):
        abort(400, description="path must be a string")

    relative_path = relative_path.replace("\\", "/")
    if "\x00" in relative_path:
        abort(400, description="invalid path")
    if relative_path.startswith("/") or re.match(r"^[A-Za-z]:", relative_path):
        abort(400, description="absolute paths are not allowed")
    parts = relative_path.split("/") if relative_path else []
    if any(part in ("", ".", "..") for part in parts):
        abort(400, description="invalid path")
    if any(":" in part for part in parts):
        abort(400, description="invalid path")
    if any(part.casefold() == ".chunks" for part in parts):
        abort(404)

    root = os.path.realpath(get_save_dir())
    candidate = root
    for part in parts:
        candidate = os.path.join(candidate, part)
        # Do not follow file or directory symlinks from a client request.
        if os.path.islink(candidate):
            abort(403, description="symbolic links are not available")

    resolved = os.path.realpath(candidate)
    try:
        inside_root = os.path.normcase(os.path.commonpath([root, resolved])) == os.path.normcase(root)
    except ValueError:
        inside_root = False
    if not inside_root:
        abort(403, description="path is outside the transfer folder")

    resolved_rel = os.path.relpath(resolved, root)
    if resolved_rel != "." and any(part.casefold() == ".chunks" for part in resolved_rel.split(os.sep)):
        abort(404)
    if not os.path.exists(resolved):
        abort(404)
    return resolved


def relative_save_path(path):
    return os.path.relpath(path, os.path.realpath(get_save_dir())).replace(os.sep, "/")


def collect_archive_entries(base_path, selected_paths):
    """Return deduplicated (source, archive name, is_dir, size) ZIP entries."""
    base_real = os.path.realpath(base_path)
    found = {}

    def add_file(source):
        archive_name = os.path.relpath(source, base_real).replace(os.sep, "/")
        if archive_name.startswith("../") or archive_name == "..":
            abort(403, description="selection is outside the current folder")
        found.setdefault(archive_name, (source, archive_name, False, os.path.getsize(source)))

    def walk_directory(directory):
        try:
            with os.scandir(directory) as scan:
                children = sorted(scan, key=lambda child: child.name.casefold())
        except OSError:
            abort(403, description="cannot read selected folder")
        if not children:
            archive_name = os.path.relpath(directory, base_real).replace(os.sep, "/")
            if archive_name not in (".", ""):
                found.setdefault(archive_name + "/", (directory, archive_name + "/", True, 0))
        for child in children:
            if child.name.casefold() == ".chunks" or child.is_symlink():
                continue
            child_path = os.path.join(directory, child.name)
            resolve_save_path(relative_save_path(child_path))
            try:
                if child.is_dir(follow_symlinks=False):
                    archive_name = os.path.relpath(child_path, base_real).replace(os.sep, "/")
                    found.setdefault(archive_name + "/", (child_path, archive_name + "/", True, 0))
                    walk_directory(child_path)
                elif child.is_file(follow_symlinks=False):
                    add_file(child_path)
            except OSError:
                continue

    for selected in selected_paths:
        selected_path = resolve_save_path(selected)
        try:
            is_within_base = os.path.normcase(os.path.commonpath([base_real, selected_path])) == os.path.normcase(base_real)
        except ValueError:
            is_within_base = False
        if not is_within_base or selected_path == base_real:
            abort(403, description="selection is outside the current folder")
        if os.path.isdir(selected_path):
            archive_name = os.path.relpath(selected_path, base_real).replace(os.sep, "/")
            found.setdefault(archive_name + "/", (selected_path, archive_name + "/", True, 0))
            walk_directory(selected_path)
        elif os.path.isfile(selected_path):
            add_file(selected_path)
        else:
            abort(400, description="selected item is not a file or folder")

    entries = list(found.values())
    if not entries:
        abort(400, description="selection contains no downloadable files")
    if len(entries) > MAX_ZIP_FILES or sum(entry[3] for entry in entries) > MAX_ZIP_BYTES:
        abort(413, description="selection exceeds ZIP limits")
    return entries



def read_done():
    data = {}
    # Read the old destination-local record file during the transition so
    # existing completed-upload skip records remain usable.
    for path in (os.path.join(LEGACY_TMP_DIR, "done.json"), DONE_FILE):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data.update(loaded)
        except (OSError, ValueError):
            continue
    return data


def write_done(data):
    tmp = DONE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, DONE_FILE)


def mark_done(upload_id, rel_path, destination):
    with done_lock:
        data = read_done()
        data[upload_id] = {"saved": rel_path, "destination": destination}
        write_done(data)


def clear_done(upload_id):
    with done_lock:
        data = read_done()
        if data.pop(upload_id, None) is not None:
            write_done(data)


def safe_parts(rel):
    """Turn 'My Folder/sub/a b.jpg' into sanitised path parts. Drops '', '.', '..' and separators."""
    parts = [secure_filename(p) for p in re.split(r"[\\/]+", rel or "")]
    parts = [p for p in parts if p]
    return parts or ["file"]


def unique_path(directory, name):
    path = os.path.join(directory, name)
    if os.path.exists(path):
        name = f"{uuid.uuid4().hex[:8]}_{name}"
        path = os.path.join(directory, name)
    return name, path


def extract_zip(zip_path, dest_dir, zip_stem):
    """Extract a zip next to itself. Returns (root_folder_name, file_count).

    If the archive has a single top-level folder (what iOS Compress produces for a
    folder), it is extracted as-is. Otherwise a folder named after the zip is created.
    Every member path is sanitised, so entries cannot escape the destination.
    """
    with zipfile.ZipFile(zip_path) as zf:
        entries = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw = info.filename.replace("\\", "/")
            if raw.startswith("__MACOSX/") or os.path.basename(raw) in (".DS_Store", "Thumbs.db"):
                continue
            entries.append((info, safe_parts(raw)))
        if not entries:
            raise ValueError("zip is empty")
        if len(entries) > MAX_ZIP_FILES or sum(i.file_size for i, _ in entries) > MAX_ZIP_BYTES:
            raise ValueError("zip exceeds size limits")

        single_top = len({p[0] for _, p in entries}) == 1 and all(len(p) > 1 for _, p in entries)
        if single_top:
            root = entries[0][1][0]
            base_dir = dest_dir
        else:
            root = secure_filename(zip_stem) or "extracted"
            base_dir = os.path.join(dest_dir, root)

        written_total = 0
        for info, parts in entries:
            target_dir = os.path.join(base_dir, *parts[:-1])
            os.makedirs(target_dir, exist_ok=True)
            _, target = unique_path(target_dir, parts[-1])
            with zf.open(info) as src, open(target, "wb") as dst:
                while True:
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    written_total += len(block)
                    if written_total > MAX_ZIP_BYTES:
                        raise ValueError("zip exceeds size limits")
                    dst.write(block)
        return root, len(entries)


def upload_dir(upload_id):
    current = os.path.join(TMP_DIR, upload_id)
    legacy = os.path.join(LEGACY_TMP_DIR, upload_id)
    if os.path.isdir(current) or not os.path.isdir(legacy):
        return current
    return legacy


def load_meta(upload_id):
    if not ID_RE.match(upload_id or ""):
        return None
    path = os.path.join(upload_dir(upload_id), "meta.json")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def received_chunks(upload_id, total):
    d = upload_dir(upload_id)
    return [i for i in range(total) if os.path.exists(os.path.join(d, f"part_{i}"))]


@app.route("/")
def index():
    from flask_wtf.csrf import generate_csrf
    return render_template("index.html", csrf_token_value=generate_csrf(),
                           can_delete=current_user.is_authenticated and current_user.role == "admin")


@app.route("/clipboard")
def clipboard_sender_page():
    return render_template("clipboard_sender.html", addresses=connection_ipv4_addresses(),
                           port=int(os.getenv("SBM_PORT", "8000")),
                           clipboard_api_key=get_clipboard_api_key())


def _clipboard_peer_is_local():
    try:
        address = ipaddress.ip_address(request.remote_addr or "")
        if getattr(address, "ipv4_mapped", None):
            address = address.ipv4_mapped
        return address.is_private or address.is_loopback or address.is_link_local
    except ValueError:
        return False


def _allow_clipboard_send(peer):
    now = time.monotonic()
    with clipboard_rate_lock:
        for old_peer in [key for key, events in clipboard_send_events.items()
                         if not events or now - events[-1] > 600]:
            clipboard_send_events.pop(old_peer, None)
        events = clipboard_send_events.setdefault(peer, [])
        events[:] = [stamp for stamp in events if now - stamp < 60]
        if len(events) >= 30 or (events and now - events[-1] < 0.25):
            return False
        events.append(now)
        return True


@app.route("/api/clipboard", methods=["POST"])
@csrf.exempt
def receive_clipboard_text():
    """Trusted-LAN endpoint for a Shortcut to set laptop text."""
    return _process_clipboard_request(require_local=True)


@app.route("/api/clipboard/image", methods=["POST"])
@csrf.exempt
def receive_clipboard_image():
    """Receive one image file and place it on the Windows image clipboard."""
    return _process_clipboard_image_request(require_local=True)


def _clipboard_request_authorized(require_local):
    supplied_key = request.headers.get("X-SBM-Clipboard-Key", "")
    if not supplied_key or not hmac.compare_digest(supplied_key, get_clipboard_api_key()):
        return jsonify(error="Missing or invalid clipboard API key."), 401
    if require_local and not _clipboard_peer_is_local():
        return jsonify(error="Clipboard sending is available only from a local network."), 403
    return None


def _process_clipboard_request(require_local):
    denied = _clipboard_request_authorized(require_local)
    if denied:
        return denied
    if not request.is_json:
        return jsonify(error="Send JSON with a text field."), 415
    if request.content_length is None or request.content_length > MAX_CLIPBOARD_TEXT_BYTES + 4096:
        return jsonify(error="Clipboard text is too large or the request size is missing."), 413
    payload = request.get_json(silent=True)
    text_value = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text_value, str):
        return jsonify(error="The JSON text field must be a string."), 400
    if not text_value or "\x00" in text_value:
        return jsonify(error="Text must be non-empty and cannot contain a null character."), 400
    try:
        text_size = len(text_value.encode("utf-16-le"))
    except UnicodeEncodeError:
        return jsonify(error="Text contains invalid Unicode characters."), 400
    if text_size > MAX_CLIPBOARD_TEXT_BYTES:
        return jsonify(error="Clipboard text exceeds the 256 KB limit."), 413
    peer = request.remote_addr or "unknown"
    if not _allow_clipboard_send(peer):
        return jsonify(error="Too many clipboard sends. Wait briefly and try again."), 429
    if os.name != "nt":
        return jsonify(error="The laptop clipboard bridge is available in the Windows app."), 501
    request_id = uuid.uuid4().hex[:12]
    try:
        set_windows_clipboard_text(text_value)
    except OSError:
        app.logger.warning("Could not set Windows clipboard text from local peer %s", peer, exc_info=True)
        return jsonify(error="Windows could not update the clipboard. Try again in a moment."), 503
    app.logger.info("Clipboard request id=%s Windows clipboard updated", request_id)
    _notify_clipboard_url(text_value, request_id)
    return jsonify(ok=True, message="Text copied to the laptop clipboard.")


def _process_clipboard_image_request(require_local):
    denied = _clipboard_request_authorized(require_local)
    if denied:
        return denied
    if request.mimetype not in {"application/octet-stream", "binary/octet-stream"} \
            and not (request.mimetype or "").startswith("image/"):
        return jsonify(error="Send one image as a raw file request body."), 415
    if request.content_length is None or request.content_length > MAX_CLIPBOARD_IMAGE_BYTES:
        return jsonify(error="Image is too large or request size is missing. Maximum is 20 MB."), 413
    image_bytes = request.get_data(cache=False, as_text=False)
    if not image_bytes:
        return jsonify(error="The image request body is empty."), 400
    peer = request.remote_addr or "unknown"
    if not _allow_clipboard_send(peer):
        return jsonify(error="Too many clipboard sends. Wait briefly and try again."), 429
    if os.name != "nt":
        return jsonify(error="The laptop image clipboard is available in the Windows app."), 501

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(image_bytes)) as source:
                if source.width * source.height > MAX_CLIPBOARD_IMAGE_PIXELS:
                    return jsonify(error="Image dimensions exceed the 50 megapixel limit."), 413
                image = ImageOps.exif_transpose(source)
                image.load()
                if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    flattened = Image.new("RGB", rgba.size, "white")
                    flattened.paste(rgba, mask=rgba.getchannel("A"))
                    image = flattened
                else:
                    image = image.convert("RGB")
                bitmap = BytesIO()
                image.save(bitmap, format="BMP")
                dib_data = bitmap.getvalue()[14:]  # CF_DIB excludes the BMP file header.
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning,
            OSError, ValueError) as exc:
        return jsonify(error="Unsupported or invalid image. Send a JPEG, PNG, GIF, WebP, or HEIC image."), 400
    try:
        set_windows_clipboard_image(dib_data)
    except OSError:
        app.logger.warning("Could not set Windows clipboard image from peer %s", peer, exc_info=True)
        return jsonify(error="Windows could not update the image clipboard. Try again."), 503
    return jsonify(ok=True, message="Image copied to the laptop clipboard.")


@app.route("/remote-mouse")
@login_required
def remote_mouse_page():
    if os.name != "nt":
        abort(501, description="Remote mouse control is currently available in the Windows app.")
    from flask_wtf.csrf import generate_csrf
    return render_template("remote_mouse.html", csrf_token_value=generate_csrf())


def _remote_json():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        abort(400, description="A JSON request body is required.")
    return payload


def _remote_api_login_required(view):
    from functools import wraps
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            return jsonify(error="Sign in to use remote mouse control."), 401
        return view(*args, **kwargs)
    return wrapped


def _active_remote_lease(payload):
    _expire_remote_control()
    lease_id = payload.get("control_id")
    with remote_control_lock:
        control = active_remote_control
        if (not control or control["user_id"] != current_user.id
                or not isinstance(lease_id, str) or not secrets.compare_digest(control["id"], lease_id)):
            abort(409, description="Remote mouse session expired or is no longer active.")
        control["last_seen"] = time.monotonic()
        return control


@app.route("/api/remote-mouse/start", methods=["POST"])
@_remote_api_login_required
def start_remote_mouse():
    if os.name != "nt":
        return jsonify(error="Remote mouse control is currently available in the Windows app."), 501
    _expire_remote_control()
    global active_remote_control
    with remote_control_lock:
        if active_remote_control:
            return jsonify(error="Another phone is currently controlling this laptop."), 409
        control_id = secrets.token_urlsafe(32)
        active_remote_control = {"id": control_id, "user_id": current_user.id,
                                 "last_seen": time.monotonic(), "buttons": set(), "input_times": []}
    return jsonify(control_id=control_id, timeout_seconds=REMOTE_CONTROL_TIMEOUT_SECONDS)


@app.route("/api/remote-mouse/input", methods=["POST"])
@_remote_api_login_required
def remote_mouse_input():
    if os.name != "nt":
        return jsonify(error="Remote mouse control is currently available in the Windows app."), 501
    payload = _remote_json()
    control = _active_remote_lease(payload)
    action = payload.get("action")
    user32 = ctypes.windll.user32
    with remote_control_lock:
        if active_remote_control is not control:
            abort(409, description="Remote mouse session is no longer active.")
        now = time.monotonic()
        control["input_times"] = [stamp for stamp in control["input_times"] if now - stamp < 1]
        if len(control["input_times"]) >= 50:
            abort(429, description="Mouse input is arriving too quickly.")
        control["input_times"].append(now)
        if action == "move":
            dx, dy = payload.get("dx"), payload.get("dy")
            if (isinstance(dx, bool) or isinstance(dy, bool)
                    or not isinstance(dx, (int, float)) or not isinstance(dy, (int, float))
                    or not (-250 <= dx <= 250) or not (-250 <= dy <= 250)):
                abort(400, description="Mouse movement is outside the allowed range.")
            from ctypes import wintypes
            point = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(point)):
                abort(500, description="Could not read the laptop cursor position.")
            min_x, min_y = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
            width, height = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
            x = max(min_x, min(min_x + width - 1, point.x + round(dx * 1.7)))
            y = max(min_y, min(min_y + height - 1, point.y + round(dy * 1.7)))
            user32.SetCursorPos(x, y)
        elif action == "click":
            button = payload.get("button")
            if button not in ("left", "right"):
                abort(400, description="Unknown mouse button.")
            down, up = ((MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if button == "left"
                        else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP))
            user32.mouse_event(down, 0, 0, 0, 0)
            user32.mouse_event(up, 0, 0, 0, 0)
        elif action == "button":
            button, pressed = payload.get("button"), payload.get("pressed")
            if button not in ("left", "right") or not isinstance(pressed, bool):
                abort(400, description="Invalid button state.")
            down, up = ((MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if button == "left"
                        else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP))
            if pressed and button not in control["buttons"]:
                user32.mouse_event(down, 0, 0, 0, 0)
                control["buttons"].add(button)
            elif not pressed and button in control["buttons"]:
                user32.mouse_event(up, 0, 0, 0, 0)
                control["buttons"].discard(button)
        elif action == "scroll":
            amount = payload.get("amount")
            if isinstance(amount, bool) or not isinstance(amount, int) or not -8 <= amount <= 8:
                abort(400, description="Scroll amount is outside the allowed range.")
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, -amount * WHEEL_DELTA, 0)
        else:
            abort(400, description="Unknown remote mouse action.")
    return jsonify(ok=True)


@app.route("/api/remote-mouse/heartbeat", methods=["POST"])
@_remote_api_login_required
def remote_mouse_heartbeat():
    _active_remote_lease(_remote_json())
    return jsonify(ok=True)


@app.route("/api/remote-mouse/stop", methods=["POST"])
@_remote_api_login_required
def stop_remote_mouse():
    payload = _remote_json()
    _expire_remote_control()
    global active_remote_control
    with remote_control_lock:
        control = active_remote_control
        lease_id = payload.get("control_id")
        if (control and control["user_id"] == current_user.id and isinstance(lease_id, str)
                and secrets.compare_digest(control["id"], lease_id)):
            _release_remote_buttons(control)
            active_remote_control = None
    return jsonify(ok=True)


def connection_ipv4_addresses():
    addresses = set()
    try:
        import psutil
        interface_states = psutil.net_if_stats()
        for name, interface_addresses in psutil.net_if_addrs().items():
            state = interface_states.get(name)
            if state is not None and not state.isup:
                continue
            for interface_address in interface_addresses:
                if interface_address.family != socket.AF_INET:
                    continue
                address = ipaddress.ip_address(interface_address.address)
                if not address.is_loopback and not address.is_link_local:
                    addresses.add(str(address))
    except ImportError:
        try:
            for result in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                address = ipaddress.ip_address(result[4][0])
                if not address.is_loopback and not address.is_link_local:
                    addresses.add(str(address))
        except OSError:
            app.logger.exception("Could not enumerate laptop IPv4 addresses")
    except OSError:
        app.logger.exception("Could not enumerate laptop IPv4 addresses")
    return sorted(addresses) or ["127.0.0.1"]


@app.route("/connect")
def connection_qr_page():
    addresses = connection_ipv4_addresses()
    return render_template("connect.html", addresses=addresses, port=int(os.getenv("SBM_PORT", "8000")))


@app.route("/connect/qr.svg")
def connection_qr_image():
    address = request.args.get("ip", "")
    if address not in connection_ipv4_addresses():
        abort(400, description="Choose one of this laptop's detected IPv4 addresses.")
    import qrcode
    from qrcode.image.svg import SvgPathImage

    target = f"http://{address}:{int(os.getenv('SBM_PORT', '8000'))}/"
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
    qr.add_data(target)
    image = qr.make_image(image_factory=SvgPathImage)
    output = BytesIO()
    image.save(output)
    output.seek(0)
    return send_file(output, mimetype="image/svg+xml", max_age=0)


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".3gp"}


def list_fixed_drives():
    """Return Windows fixed drive roots only; mapped/network/removable drives are excluded."""
    if os.name != "nt":
        return []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    roots = []
    for index in range(26):
        if mask & (1 << index):
            root = f"{chr(65 + index)}:\\"
            if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
                roots.append(root)
    return roots


def get_save_dir(ensure_exists=True):
    """Return the database-configured destination, recreating it when missing."""
    configured = SAVE_DIR
    setting = db.session.get(AppSetting, "save_dir")
    if setting and setting.value:
        configured = setting.value
    configured = os.path.abspath(os.path.expanduser(configured))
    if ensure_exists:
        os.makedirs(configured, exist_ok=True)
    return configured


def ensure_app_settings():
    """Seed the first destination from SBM_SAVE_DIR/default and ensure it exists."""
    setting = db.session.get(AppSetting, "save_dir")
    if setting is None:
        setting = AppSetting(key="save_dir", value=SAVE_DIR)
        db.session.add(setting)
        db.session.commit()
    os.makedirs(setting.value, exist_ok=True)
    return setting.value


def validate_save_directory(path, create=False):
    """Validate a destination as a non-reparse directory on an accessible fixed drive."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise ValueError("Choose a valid folder path.")
    candidate = os.path.abspath(os.path.expanduser(path.strip()))
    root = next((item for item in list_fixed_drives()
                 if os.path.normcase(os.path.splitdrive(item)[0]) == os.path.normcase(os.path.splitdrive(candidate)[0])), None)
    if root is None:
        raise ValueError("Choose a folder on an accessible fixed drive.")
    root_real = os.path.realpath(root)
    current = root_real
    relative = os.path.relpath(candidate, root_real)
    if relative != ".":
        for part in relative.split(os.sep):
            if part in (".", ".."):
                raise ValueError("Folder path must stay inside a fixed drive.")
            current = os.path.join(current, part)
            if os.path.lexists(current) and _is_reparse_point(current):
                raise ValueError("Folders reached through junctions or symbolic links are not supported.")
    if create:
        os.makedirs(candidate, exist_ok=True)
    if not os.path.isdir(candidate):
        raise ValueError("That folder does not exist.")
    resolved = os.path.realpath(candidate)
    try:
        if os.path.normcase(os.path.commonpath([root_real, resolved])) != os.path.normcase(root_real):
            raise ValueError("Folder path must stay inside the selected fixed drive.")
    except ValueError as error:
        if str(error).startswith("Folder path"):
            raise
        raise ValueError("Folder path must stay inside the selected fixed drive.") from error
    if _path_contains(os.path.realpath(app.instance_path), resolved) or _path_contains(resolved, os.path.realpath(app.instance_path)):
        raise ValueError("The upload destination cannot overlap SBM's private application data folder.")
    if _path_contains(os.path.realpath(LEGACY_TMP_DIR), resolved):
        raise ValueError("The upload destination cannot be inside SBM's legacy temporary folder.")
    probe = os.path.join(resolved, f".sbm-write-check-{uuid.uuid4().hex}")
    try:
        with open(probe, "xb"):
            pass
    except OSError as error:
        raise ValueError("SBM cannot write to that folder.") from error
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass
    return resolved


def validate_folder_name(name):
    if not isinstance(name, str):
        raise ValueError("Enter a folder name.")
    name = name.strip()
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if (not name or len(name) > 255 or name in (".", "..") or name.endswith((".", " "))
            or any(ord(char) < 32 or char in '<>:/\\|?*"' for char in name)
            or name.split(".", 1)[0].upper() in reserved):
        raise ValueError("Use a valid Windows folder name without reserved characters.")
    return name


def validate_rename_name(name):
    if not isinstance(name, str):
        raise ValueError("Enter a file or folder name.")
    name = name.strip()
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if (not name or len(name) > 255 or name in (".", "..") or name.endswith((".", " "))
            or any(ord(char) < 32 or char in '<>:/\\|?*"' for char in name)
            or name.split(".", 1)[0].upper() in reserved):
        raise ValueError("Use a valid file or folder name without reserved characters.")
    return name


def _done_record(record):
    """Read both legacy string records and destination-aware records."""
    if isinstance(record, dict):
        return record.get("saved", ""), record.get("destination", "")
    return (record, SAVE_DIR) if isinstance(record, str) else ("", "")


def _is_reparse_point(path):
    try:
        if os.path.islink(path):
            return True
        junction_check = getattr(os.path, "isjunction", None)
        if junction_check and junction_check(path):
            return True
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
        import stat
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return True


def resolve_drive_path(drive, relative_path=""):
    if not isinstance(drive, str) or not re.fullmatch(r"[A-Za-z]:", drive):
        abort(400, description="invalid drive")
    root = next((item for item in list_fixed_drives() if item[:2].casefold() == drive.casefold()), None)
    if not root:
        abort(404, description="drive is unavailable")
    if not isinstance(relative_path, str):
        abort(400, description="path must be a string")
    normalized = relative_path.replace("\\", "/")
    if "\x00" in normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        abort(400, description="absolute paths are not allowed")
    parts = normalized.split("/") if normalized else []
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        abort(400, description="invalid path")
    root_real = os.path.realpath(root)
    candidate = root_real
    for part in parts:
        candidate = os.path.join(candidate, part)
        if _is_reparse_point(candidate):
            abort(403, description="symbolic links and junctions are not available")
    resolved = os.path.realpath(candidate)
    try:
        if os.path.normcase(os.path.commonpath([root_real, resolved])) != os.path.normcase(root_real):
            abort(403, description="path is outside the selected drive")
    except ValueError:
        abort(403, description="path is outside the selected drive")

    internal_roots = [os.path.realpath(TMP_DIR), os.path.realpath(app.instance_path),
                      os.path.realpath(LEGACY_TMP_DIR)]
    for internal in internal_roots:
        try:
            if os.path.normcase(os.path.commonpath([internal, resolved])) == os.path.normcase(internal):
                abort(404)
        except ValueError:
            pass
    # Keep the upload implementation's private state hidden if it is on the selected drive.
    configured_save_dir = get_save_dir()
    if os.path.normcase(os.path.splitdrive(resolved)[0]) == os.path.normcase(os.path.splitdrive(configured_save_dir)[0]):
        try:
            if os.path.normcase(os.path.commonpath([os.path.realpath(configured_save_dir), resolved])) == os.path.normcase(os.path.realpath(configured_save_dir)):
                rel = os.path.relpath(resolved, os.path.realpath(configured_save_dir))
                if rel != "." and any(part.casefold() == ".chunks" for part in rel.split(os.sep)):
                    abort(404)
        except ValueError:
            pass
    if not os.path.exists(resolved):
        abort(404)
    return resolved


def drive_relative_path(root, path):
    return os.path.relpath(path, root).replace(os.sep, "/") if os.path.normcase(path) != os.path.normcase(root) else ""


def _path_contains(parent, child):
    """Return whether child is parent or a descendant of parent."""
    try:
        return os.path.normcase(os.path.commonpath([parent, child])) == os.path.normcase(parent)
    except ValueError:
        return False


def _validate_recursive_delete(path, drive_root):
    """Preflight a directory before recursive removal; never cross reparse points or app data."""
    target = os.path.realpath(path)
    root = os.path.realpath(drive_root)
    if os.path.normcase(target) == os.path.normcase(root):
        abort(400, description="a drive root cannot be deleted")

    protected = [os.path.realpath(TMP_DIR), os.path.realpath(app.instance_path)]
    configured_save_dir = get_save_dir()
    if os.path.normcase(os.path.splitdrive(target)[0]) == os.path.normcase(os.path.splitdrive(configured_save_dir)[0]):
        protected.append(os.path.realpath(os.path.join(configured_save_dir, ".chunks")))
    protected.append(os.path.realpath(LEGACY_TMP_DIR))
    for protected_path in protected:
        if _path_contains(target, protected_path) or _path_contains(protected_path, target):
            abort(403, description="folders containing SBM internal data cannot be deleted")

    # A selected folder can contain junctions even though the selected path itself is safe.
    # Reject them during preflight so deletion never traverses into another location.
    for current, dirs, files in os.walk(path, topdown=True, followlinks=False):
        for name in dirs + files:
            child = os.path.join(current, name)
            if _is_reparse_point(child):
                abort(403, description="folders containing symbolic links or junctions cannot be deleted")
            resolved = os.path.realpath(child)
            if not _path_contains(root, resolved):
                abort(403, description="folder contains a path outside the selected drive")
        dirs[:] = [name for name in dirs if not _is_reparse_point(os.path.join(current, name))]


def _queue_audit(action, drive, path):
    audit_buffer.add(app, current_user.id, action, drive.upper(), path.replace("\\", "/"))


def cleanup_thumbnail_cache(max_age_seconds=THUMBNAIL_CACHE_MAX_AGE_SECONDS, now=None):
    """Prune old cache files owned by the thumbnail/preview endpoints."""
    now = time.time() if now is None else now
    removed_files = removed_bytes = 0
    try:
        entries = list(os.scandir(thumbnail_dir))
    except OSError:
        app.logger.exception("Could not scan the thumbnail cache")
        return {"files": 0, "bytes": 0}
    for entry in entries:
        cache_file = re.fullmatch(r"[0-9a-f]{64}\.(?:jpg|png)", entry.name)
        partial_file = re.fullmatch(r"[0-9a-f]{64}\.(?:jpg|png)\.[0-9a-f]{32}\.tmp", entry.name)
        if not cache_file and not partial_file:
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            expiry = max_age_seconds if cache_file else min(max_age_seconds, 24 * 60 * 60)
            if now - info.st_mtime < expiry:
                continue
            os.remove(entry.path)
            removed_files += 1
            removed_bytes += info.st_size
        except OSError:
            app.logger.debug("Could not remove expired thumbnail cache file %s", entry.path, exc_info=True)
    if removed_files:
        app.logger.info("Removed %s expired thumbnail cache files (%s bytes)", removed_files, removed_bytes)
    return {"files": removed_files, "bytes": removed_bytes}


class ThumbnailCleanupWorker:
    def __init__(self, interval_seconds, max_age_seconds):
        self.interval_seconds = interval_seconds
        self.max_age_seconds = max_age_seconds
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sbm-thumbnail-cleaner", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.wait(self.interval_seconds):
            cleanup_thumbnail_cache(self.max_age_seconds)

    def shutdown(self):
        self.stop_event.set()
        self.thread.join(timeout=2)


def start_thumbnail_cleanup_worker(interval_seconds=THUMBNAIL_CLEANUP_INTERVAL_SECONDS,
                                   max_age_seconds=THUMBNAIL_CACHE_MAX_AGE_SECONDS):
    cleanup_thumbnail_cache(max_age_seconds)
    worker = ThumbnailCleanupWorker(interval_seconds, max_age_seconds)
    atexit.register(worker.shutdown)
    return worker


def _ticket(user_id, kind, drive, path, filename=None):
    token = secrets.token_urlsafe(32)
    expires = time.time() + 3600
    with download_ticket_lock:
        for old in [key for key, value in download_tickets.items() if value["expires"] < time.time()]:
            download_tickets.pop(old, None)
        download_tickets[token] = {"user_id": user_id, "kind": kind, "drive": drive, "path": path,
                                  "filename": filename, "expires": expires}
    return token


def get_public_share_base_url():
    """Resolve the HTTPS origin for the existing, clipboard-bridge ngrok tunnel."""
    configured = os.getenv("SBM_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        parsed = urlparse(configured)
        if parsed.scheme == "https" and parsed.netloc and parsed.path in {"", "/"} \
                and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment:
            return configured
        return None

    inspector = os.getenv("SBM_NGROK_INSPECTOR_URL", "http://127.0.0.1:4040").rstrip("/")
    bridge_port = int(os.getenv("SBM_CLIPBOARD_BRIDGE_PORT", "8765"))
    try:
        request_ = Request(inspector + "/api/tunnels", headers={"Accept": "application/json"})
        with build_opener(ProxyHandler({})).open(request_, timeout=0.7) as response:
            tunnels = json.loads(response.read(1024 * 1024)).get("tunnels", [])
        for tunnel in tunnels:
            public_url = str(tunnel.get("public_url", "")).rstrip("/")
            address = str((tunnel.get("config") or {}).get("addr", ""))
            try:
                parsed_public = urlparse(public_url)
                parsed_address = urlparse(address if "://" in address else "http://" + address)
                address_port = parsed_address.port
            except ValueError:
                continue
            if (parsed_public.scheme == "https" and parsed_public.netloc
                    and not parsed_public.username and not parsed_public.password
                    and address_port == bridge_port):
                return public_url
    except (OSError, ValueError, json.JSONDecodeError):
        app.logger.info("Public share link unavailable: ngrok inspector is not responding")
    return None


def _hash_share_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _share_is_active(share):
    if not share or share.revoked_at:
        return False
    expires_at = share.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at > datetime.now(timezone.utc)


def _share_status(share):
    if share.revoked_at:
        return "revoked"
    return "active" if _share_is_active(share) else "expired"


def _owned_share_or_404(share_id):
    share = db.session.get(Share, share_id)
    if not share or (share.owner_user_id != current_user.id and current_user.role != "admin"):
        abort(404)
    return share


@app.route("/api/share-links", methods=["GET"])
@login_required
def list_share_links():
    query = Share.query
    if current_user.role != "admin":
        query = query.filter_by(owner_user_id=current_user.id)
    shares = query.order_by(Share.created_at.desc()).limit(200).all()
    result = []
    for share in shares:
        entries = [{"name": entry.name, "type": entry.item_type, "drive": entry.drive}
                   for entry in share.entries]
        counts = dict(db.session.query(ShareAccessEvent.action, func.count(ShareAccessEvent.id))
                      .filter_by(share_id=share.id).group_by(ShareAccessEvent.action).all())
        result.append({
            "id": share.id,
            "created_at": share.created_at.isoformat(),
            "expires_at": share.expires_at.isoformat(),
            "status": _share_status(share),
            "entries": entries,
            "views": counts.get("view", 0),
            "previews": counts.get("preview", 0),
            "downloads": counts.get("download", 0) + counts.get("archive", 0),
            "has_passcode": bool(share.passcode_hash),
        })
    return jsonify(shares=result)


@app.route("/api/share-links", methods=["POST"])
@login_required
def create_share_link():
    body = request.get_json(silent=True) or {}
    requested = body.get("items")
    if not isinstance(requested, list) or not requested or len(requested) > 2000:
        return jsonify(error="Select between 1 and 2,000 files or folders."), 400
    try:
        expires_days = int(body.get("expires_in_days", 7))
    except (TypeError, ValueError):
        expires_days = 0
    if expires_days not in {1, 7, 30}:
        return jsonify(error="Choose an expiry of 1, 7, or 30 days."), 400
    passcode = body.get("passcode", "")
    if not isinstance(passcode, str) or (passcode and not 4 <= len(passcode) <= 64):
        return jsonify(error="A passcode must be 4 to 64 characters."), 400
    base_url = get_public_share_base_url()
    if not base_url:
        return jsonify(error="The ngrok HTTPS link is unavailable. Check that ngrok is running, or set SBM_PUBLIC_BASE_URL."), 503

    checked = []
    try:
        for item in requested:
            if not isinstance(item, dict):
                raise ValueError("Invalid selected item.")
            drive = item.get("drive", "")
            relative_path = item.get("path", "")
            if not isinstance(relative_path, str) or not relative_path.strip():
                raise ValueError("Drive roots cannot be shared. Select a file or folder.")
            full_path = resolve_drive_path(drive, relative_path)
            root = next(root for root in list_fixed_drives() if root[:2].casefold() == drive[:2].casefold())
            if os.path.normcase(os.path.realpath(full_path)) == os.path.normcase(os.path.realpath(root)):
                raise ValueError("Drive roots cannot be shared.")
            if not os.path.isfile(full_path) and not os.path.isdir(full_path):
                raise ValueError("Selected items must be files or folders.")
            item_type = "directory" if os.path.isdir(full_path) else "file"
            checked.append({"drive": drive[:2].upper(), "path": drive_relative_path(root, full_path),
                            "full_path": full_path, "type": item_type,
                            "name": os.path.basename(full_path.rstrip(os.sep))})
    except (ValueError, StopIteration, HTTPException) as error:
        message = error.description if isinstance(error, HTTPException) else str(error)
        return jsonify(error=message or "A selected item is unavailable."), 400

    # Drop duplicate roots and children already covered by a selected folder.
    checked.sort(key=lambda entry: (entry["drive"], len(entry["path"].split("/")), entry["path"].casefold()))
    entries = []
    for item in checked:
        covered = any(parent["drive"] == item["drive"] and parent["type"] == "directory"
                      and _path_contains(os.path.normcase(parent["full_path"]),
                                         os.path.normcase(item["full_path"]))
                      for parent in entries)
        if not covered:
            entries.append(item)
    if not entries:
        return jsonify(error="No accessible items remain in this selection."), 400

    token = secrets.token_urlsafe(32)
    share = Share(
        owner_user_id=current_user.id,
        token_hash=_hash_share_token(token),
        public_base_url=base_url,
        passcode_hash=generate_password_hash(passcode) if passcode else None,
        expires_at=datetime.now(timezone.utc) + timedelta(days=expires_days),
    )
    for item in entries:
        share.entries.append(ShareEntry(drive=item["drive"], path=item["path"],
                                        item_type=item["type"], name=item["name"]))
    db.session.add(share)
    db.session.flush()
    db.session.add(ShareAccessEvent(share_id=share.id, action="created"))
    db.session.commit()
    return jsonify(id=share.id, url=f"{base_url}/share#{token}", expires_at=share.expires_at.isoformat()), 201


@app.route("/api/share-links/<int:share_id>/revoke", methods=["POST"])
@login_required
def revoke_share_link(share_id):
    share = _owned_share_or_404(share_id)
    if not share.revoked_at:
        share.revoked_at = datetime.now(timezone.utc)
        db.session.add(ShareAccessEvent(share_id=share.id, action="revoked"))
        db.session.commit()
    return jsonify(ok=True)


@app.route("/api/share-links/<int:share_id>/refresh", methods=["POST"])
@login_required
def refresh_share_link(share_id):
    share = _owned_share_or_404(share_id)
    if not _share_is_active(share):
        return jsonify(error="This share has expired or was revoked."), 410
    base_url = get_public_share_base_url()
    if not base_url:
        return jsonify(error="The ngrok HTTPS link is unavailable. Check that ngrok is running."), 503
    token = secrets.token_urlsafe(32)
    share.token_hash = _hash_share_token(token)
    share.public_base_url = base_url
    db.session.add(ShareAccessEvent(share_id=share.id, action="link_refreshed"))
    db.session.commit()
    return jsonify(url=f"{base_url}/share#{token}")


@app.route("/api/share-links/<int:share_id>/events")
@login_required
def share_link_events(share_id):
    share = _owned_share_or_404(share_id)
    events = (ShareAccessEvent.query.filter_by(share_id=share.id)
              .order_by(ShareAccessEvent.created_at.desc(), ShareAccessEvent.id.desc())
              .limit(100).all())
    return jsonify(events=[{"action": event.action, "drive": event.drive, "path": event.path,
                            "created_at": event.created_at.isoformat()} for event in events])


def authenticate_public_share(token, supplied_passcode=""):
    if not isinstance(token, str) or not token or len(token) > 200:
        abort(401)
    digest = _hash_share_token(token)
    share = Share.query.filter_by(token_hash=digest).first()
    if not share or not hmac.compare_digest(digest, share.token_hash):
        abort(404)
    if not _share_is_active(share):
        abort(410, description="This share link has expired or was revoked.")
    if share.passcode_hash:
        if not supplied_passcode:
            abort(401, description="passcode_required")
        if not check_password_hash(share.passcode_hash, supplied_passcode):
            abort(403, description="Incorrect passcode.")
    return share


def _share_entry_or_404(share, entry_id):
    try:
        entry_id = int(entry_id)
    except (TypeError, ValueError):
        abort(404)
    entry = ShareEntry.query.filter_by(id=entry_id, share_id=share.id).first()
    if not entry:
        abort(404)
    return entry


def resolve_shared_path(share, entry_id, subpath=""):
    """Resolve an item only if it remains under one of the share's stored roots."""
    entry = _share_entry_or_404(share, entry_id)
    if not isinstance(subpath, str):
        abort(400, description="invalid shared path")
    normalized = subpath.replace("\\", "/")
    if "\x00" in normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        abort(400, description="invalid shared path")
    parts = normalized.split("/") if normalized else []
    if any(not part or part in {".", ".."} or ":" in part for part in parts):
        abort(400, description="invalid shared path")
    if entry.item_type != "directory" and parts:
        abort(404)
    joined = "/".join(part for part in (entry.path, normalized) if part)
    full_path = resolve_drive_path(entry.drive, joined)
    root_path = resolve_drive_path(entry.drive, entry.path)
    try:
        within = os.path.normcase(os.path.commonpath([os.path.realpath(root_path), os.path.realpath(full_path)])) \
            == os.path.normcase(os.path.realpath(root_path))
    except ValueError:
        within = False
    if not within:
        abort(404)
    return entry, full_path


def _public_item_type(path):
    if os.path.isdir(path):
        return "directory"
    extension = os.path.splitext(path)[1].lower()
    if extension in IMAGE_EXTENSIONS:
        return "image"
    if extension in VIDEO_EXTENSIONS:
        return "video"
    return "file"


def list_public_share_items(share, entry_id=None, subpath=""):
    if entry_id is None:
        items = []
        for entry in share.entries:
            try:
                _entry, path = resolve_shared_path(share, entry.id, "")
                if not os.path.isfile(path) and not os.path.isdir(path):
                    continue
                info = os.stat(path)
                items.append({"entry_id": entry.id, "subpath": "", "name": entry.name,
                              "type": _public_item_type(path),
                              "size": info.st_size if os.path.isfile(path) else None,
                              "modified_at": info.st_mtime})
            except (OSError, HTTPException):
                continue
        return items, ""

    entry, directory = resolve_shared_path(share, entry_id, subpath)
    if not os.path.isdir(directory):
        abort(400, description="shared item is not a folder")
    items = []
    try:
        with os.scandir(directory) as scan:
            children = sorted(scan, key=lambda child: (not child.is_dir(follow_symlinks=False), child.name.casefold()))
    except OSError:
        abort(403, description="this shared folder cannot be read")
    for child in children:
        child_path = os.path.join(directory, child.name)
        try:
            if _is_reparse_point(child_path):
                continue
            relative = "/".join(part for part in (subpath, child.name) if part)
            _resolved_entry, resolved = resolve_shared_path(share, entry.id, relative)
            is_dir = child.is_dir(follow_symlinks=False)
            if (is_dir and not os.path.isdir(resolved)) or (not is_dir and not os.path.isfile(resolved)):
                continue
            stat_result = child.stat(follow_symlinks=False)
            items.append({"entry_id": entry.id, "subpath": relative, "name": child.name,
                          "type": "directory" if is_dir else _public_item_type(resolved),
                          "size": None if is_dir else stat_result.st_size,
                          "modified_at": stat_result.st_mtime})
        except (OSError, HTTPException):
            continue
    return items, entry.name if not subpath else os.path.basename(subpath)


def public_share_thumbnail_response(share, entry_id, subpath=""):
    """Serve a small cached image rendition after enforcing the share boundary."""
    _entry, path = resolve_shared_path(share, entry_id, subpath)
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS:
        abort(415, description="thumbnail is available for shared images only")
    cached_path, mimetype = _image_preview_file(path, max_dimension=256, quality=82)
    try:
        os.utime(cached_path, None)
    except OSError:
        pass
    response = send_file(cached_path, mimetype=mimetype, max_age=0, conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _record_share_access(share, action, entry=None, path=None):
    db.session.add(ShareAccessEvent(
        share_id=share.id, action=action,
        drive=entry.drive if entry else None,
        path=path if path is not None else (entry.path if entry else None),
    ))
    db.session.commit()


def _public_archive_entries(share, selected_items, base_entry_id=None, base_subpath=""):
    if not isinstance(selected_items, list) or not selected_items or len(selected_items) > MAX_ZIP_FILES:
        abort(400, description="select one or more shared files or folders")
    base_entry = None
    base_path = None
    if base_entry_id is not None:
        base_entry, base_path = resolve_shared_path(share, base_entry_id, base_subpath)
        if not os.path.isdir(base_path):
            abort(400, description="current shared path is not a folder")

    entries = {}

    def drive_relative(entry, subpath):
        return "/".join(part for part in (entry.path, subpath) if part)

    def add_file(path, archive_name, entry, subpath):
        size = os.path.getsize(path)
        entries.setdefault(archive_name, (path, archive_name, False, size, entry.drive,
                                          drive_relative(entry, subpath), entry.id, subpath))

    def walk(directory, archive_prefix, entry, root_subpath):
        try:
            with os.scandir(directory) as scan:
                children = sorted(scan, key=lambda child: child.name.casefold())
        except OSError:
            abort(403, description="a shared folder cannot be read")
        for child in children:
            child_path = os.path.join(directory, child.name)
            if _is_reparse_point(child_path):
                continue
            child_subpath = "/".join(part for part in (root_subpath, child.name) if part)
            try:
                _entry, resolved = resolve_shared_path(share, entry.id, child_subpath)
            except HTTPException:
                continue
            arc = f"{archive_prefix}/{child.name}" if archive_prefix else child.name
            if child.is_dir(follow_symlinks=False):
                entries.setdefault(arc + "/", (resolved, arc + "/", True, 0, entry.drive,
                                                  drive_relative(entry, child_subpath), entry.id, child_subpath))
                walk(resolved, arc, entry, child_subpath)
            elif child.is_file(follow_symlinks=False):
                add_file(resolved, arc, entry, child_subpath)

    for selection in selected_items:
        if not isinstance(selection, dict):
            abort(400, description="invalid shared selection")
        entry = _share_entry_or_404(share, selection.get("entry_id"))
        subpath = selection.get("subpath", "")
        _entry, source = resolve_shared_path(share, entry.id, subpath)
        if base_entry:
            if base_entry.id != entry.id or not _path_contains(os.path.realpath(base_path), os.path.realpath(source)) \
                    or os.path.normcase(os.path.realpath(source)) == os.path.normcase(os.path.realpath(base_path)):
                abort(403, description="selection is outside the current shared folder")
            archive_name = os.path.relpath(source, base_path).replace(os.sep, "/")
        else:
            archive_name = os.path.basename(source.rstrip(os.sep))
            duplicate = archive_name in entries or any(name.split("/", 1)[0] == archive_name for name in entries)
            if duplicate:
                archive_name = f"{entry.drive[0]}-{archive_name}"

        if os.path.isdir(source):
            entries.setdefault(archive_name + "/", (source, archive_name + "/", True, 0,
                                                      entry.drive, drive_relative(entry, subpath), entry.id, subpath))
            walk(source, archive_name, entry, subpath)
        elif os.path.isfile(source):
            add_file(source, archive_name, entry, subpath)
        else:
            abort(404)

    values = list(entries.values())
    file_count = sum(not item[2] for item in values)
    total_bytes = sum(item[3] for item in values)
    if not file_count or file_count > MAX_ZIP_FILES or total_bytes > MAX_ZIP_BYTES:
        abort(413, description="the shared selection exceeds ZIP limits")
    return values


def create_public_share_ticket(share, action, entry_id=None, subpath="", selections=None,
                               base_entry_id=None, base_subpath=""):
    if action not in {"preview", "download", "archive"}:
        abort(400, description="unsupported shared action")
    token = secrets.token_urlsafe(32)
    ticket = {"share_id": share.id, "action": action, "expires": time.time() + 3600,
              "entry_id": None, "subpath": "", "archive_path": None,
              "filename": None, "mimetype": None}
    if action in {"preview", "download"}:
        entry, path = resolve_shared_path(share, entry_id, subpath)
        if not os.path.isfile(path):
            abort(400, description="shared item is not a file")
        extension = os.path.splitext(path)[1].lower()
        if action == "preview" and extension not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
            abort(415, description="this file type cannot be previewed")
        ticket.update(entry_id=entry.id, subpath=subpath,
                      drive=entry.drive, relative_path="/".join(p for p in (entry.path, subpath) if p),
                      filename=os.path.basename(path),
                      mimetype=mimetypes.guess_type(path)[0] or "application/octet-stream")
        _record_share_access(share, action, entry, ticket["relative_path"])
    else:
        entries = _public_archive_entries(share, selections or [], base_entry_id, base_subpath)
        filename = f"sbm-share-{uuid.uuid4().hex}.zip"
        os.makedirs(OUTGOING_DIR, exist_ok=True)
        temporary = os.path.join(OUTGOING_DIR, filename + ".tmp")
        archive_path = os.path.join(OUTGOING_DIR, filename)
        archive_audit = []
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                for source, archive_name, is_dir, _size, drive, relative, share_entry_id, share_subpath in entries:
                    if is_dir:
                        archive.writestr(archive_name, "")
                        continue
                    # Recheck each member immediately before adding it.
                    _entry, resolved = resolve_shared_path(share, share_entry_id, share_subpath)
                    if not os.path.isfile(resolved) or os.path.realpath(resolved) != os.path.realpath(source):
                        continue
                    archive.write(resolved, archive_name)
                    archive_audit.append(ShareAccessEvent(share_id=share.id, action="download",
                                                          drive=drive, path=relative))
            os.replace(temporary, archive_path)
            for offset in range(0, len(archive_audit), 500):
                db.session.add_all(archive_audit[offset:offset + 500])
                db.session.commit()
        except Exception:
            for candidate in (temporary, archive_path):
                try:
                    os.remove(candidate)
                except OSError:
                    pass
            raise
        _record_share_access(share, "archive")
        ticket.update(archive_path=archive_path, filename="SBM-shared-files.zip")

    with public_share_ticket_lock:
        now = time.time()
        for old_token, old_ticket in list(public_share_tickets.items()):
            if old_ticket["expires"] < now:
                if old_ticket.get("archive_path"):
                    try:
                        os.remove(old_ticket["archive_path"])
                    except OSError:
                        pass
                public_share_tickets.pop(old_token, None)
        public_share_tickets[token] = ticket
    return token


def public_share_ticket_response(token):
    with public_share_ticket_lock:
        ticket = public_share_tickets.get(token)
    if not ticket or ticket["expires"] < time.time():
        abort(404)
    share = db.session.get(Share, ticket["share_id"])
    if not _share_is_active(share):
        abort(410)
    if ticket["action"] == "archive":
        path = ticket.get("archive_path")
        if not path or not os.path.isfile(path):
            abort(404)
        response = send_file(path, mimetype="application/zip", as_attachment=True,
                             download_name=ticket["filename"], conditional=True, max_age=0)
    else:
        entry, path = resolve_shared_path(share, ticket["entry_id"], ticket["subpath"])
        if not os.path.isfile(path):
            abort(404)
        preview = ticket["action"] == "preview"
        extension = os.path.splitext(path)[1].lower()
        mimetype = ticket["mimetype"]
        if preview and extension in IMAGE_EXTENSIONS:
            path, mimetype = _image_preview_file(path)
        response = send_file(path, mimetype=mimetype, as_attachment=not preview,
                             download_name=ticket["filename"], conditional=True, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def cleanup_public_share_tickets():
    with public_share_ticket_lock:
        now = time.time()
        for token, ticket in list(public_share_tickets.items()):
            if ticket["expires"] < now:
                if ticket.get("archive_path"):
                    try:
                        os.remove(ticket["archive_path"])
                    except OSError:
                        pass
                public_share_tickets.pop(token, None)


class PublicShareTicketCleanupWorker:
    """Periodically discard expired public download tickets and staged ZIPs."""

    def __init__(self, interval_seconds=300):
        self.interval_seconds = max(30, int(interval_seconds))
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sbm-share-ticket-cleanup", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.wait(self.interval_seconds):
            try:
                cleanup_public_share_tickets()
            except Exception:
                app.logger.exception("Public share ticket cleanup failed")

    def shutdown(self):
        self.stop_event.set()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=2)


def start_public_share_cleanup_worker(interval_seconds=300):
    cleanup_public_share_tickets()
    worker = PublicShareTicketCleanupWorker(interval_seconds)
    atexit.register(worker.shutdown)
    return worker


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if User.query.filter_by(role="admin").first():
        return redirect(url_for("login"))
    token = get_setup_token(create=False)
    if request.method == "POST":
        with setup_lock:
            if User.query.filter_by(role="admin").first():
                return redirect(url_for("login"))
            submitted = request.form.get("token", "")
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            requested_save_dir = request.form.get("save_dir", "").strip() or get_save_dir()
            if not token or not hmac.compare_digest(submitted, token):
                flash("The setup token is invalid.", "error")
            elif not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username):
                flash("Use a 3–80 character username with letters, numbers, dots, underscores, or hyphens.", "error")
            elif len(password) < 12:
                flash("Use a password with at least 12 characters.", "error")
            else:
                try:
                    destination = validate_save_directory(requested_save_dir, create=True)
                except (OSError, ValueError) as error:
                    flash(str(error) or "Could not create or use that folder.", "error")
                    return render_template("setup.html", save_dir=requested_save_dir)
                setting = db.session.get(AppSetting, "save_dir")
                if setting is None:
                    setting = AppSetting(key="save_dir", value=destination)
                    db.session.add(setting)
                else:
                    setting.value = destination
                user = User(username=username, password_hash=generate_password_hash(password), role="admin")
                db.session.add(user)
                db.session.commit()
                try:
                    os.remove(os.path.join(app.instance_path, "setup.token"))
                except OSError:
                    pass
                login_user(user)
                return redirect(url_for("index"))
    return render_template("setup.html", save_dir=get_save_dir())


@app.route("/login", methods=["GET", "POST"])
def login():
    has_admin = User.query.filter_by(role="admin").first() is not None
    if not has_admin:
        ensure_setup_token()
        return redirect(url_for("setup"))
    next_url = safe_next_url(request.values.get("next", ""))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        user = User.query.filter_by(username=username, is_active=True).first()
        valid = user is not None and check_password_hash(user.password_hash, request.form.get("password", ""))
        if valid:
            login_user(user)
            return redirect(safe_next_url(request.form.get("next", "")))
        flash("Username or password is incorrect.", "error")
    return render_template("login.html", next_url=next_url)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    _stop_remote_control_for_user(current_user.id)
    logout_user()
    return redirect(url_for("index"))


@app.route("/admin/users", methods=["GET", "POST"])
@admin_required
def admin_users():
    if request.method == "POST":
        action = request.form.get("action", "create")
        if action == "disable":
            user = db.session.get(User, request.form.get("user_id", type=int))
            active_admins = User.query.filter_by(role="admin", is_active=True).count()
            if user and user.id != current_user.id and not (user.role == "admin" and user.is_active and active_admins <= 1):
                user.is_active = False
                db.session.commit()
                flash(f"Disabled {user.username}.", "success")
            else:
                flash("You cannot disable your own account or the last active admin.", "error")
        else:
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username) or len(password) < 12:
                flash("Enter a valid username and a password of at least 12 characters.", "error")
            elif User.query.filter_by(username=username).first():
                flash("That username already exists.", "error")
            else:
                db.session.add(User(username=username, password_hash=generate_password_hash(password), role="user"))
                db.session.commit()
                flash(f"Created {username}.", "success")
    users = User.query.order_by(User.username).all()
    return render_template("admin_users.html", users=users)


@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    setting = db.session.get(AppSetting, "save_dir")
    current_path = get_save_dir()
    if request.method == "POST":
        requested = request.form.get("save_dir", "").strip()
        try:
            destination = validate_save_directory(requested, create=True)
            if setting is None:
                setting = AppSetting(key="save_dir", value=destination)
                db.session.add(setting)
            else:
                setting.value = destination
            db.session.commit()
            flash("Upload destination updated.", "success")
            current_path = destination
        except (OSError, ValueError) as error:
            db.session.rollback()
            flash(str(error) or "Could not update the upload destination.", "error")
            current_path = requested
    return render_template("admin_settings.html", save_dir=current_path,
                           drives=[drive[:2] for drive in list_fixed_drives()])


@app.route("/api/settings/save-folder/browse")
@admin_required
def browse_save_folder_picker():
    drive = request.args.get("drive", "")
    path = request.args.get("path", "")
    directory = resolve_drive_path(drive, path)
    if not os.path.isdir(directory):
        abort(400, description="path is not a folder")
    root = next(item for item in list_fixed_drives() if item[:2].casefold() == drive.casefold())
    folders = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False) and not _is_reparse_point(entry.path):
                        relative = drive_relative_path(root, entry.path)
                        resolve_drive_path(drive, relative)
                        folders.append({"name": entry.name, "path": relative})
                except HTTPException:
                    continue
                except OSError:
                    continue
    except OSError:
        abort(403, description="cannot read folder")
    folders.sort(key=lambda item: item["name"].casefold())
    return jsonify(drive=drive[:2].upper(), path=drive_relative_path(root, directory), folders=folders)


@app.route("/api/settings/save-folder/create", methods=["POST"])
@admin_required
def create_save_folder():
    body = request.get_json(silent=True) or {}
    drive, path = body.get("drive", ""), body.get("path", "")
    parent = resolve_drive_path(drive, path)
    if not os.path.isdir(parent):
        abort(400, description="parent path is not a folder")
    try:
        name = validate_folder_name(body.get("name", ""))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    target = os.path.join(parent, name)
    if os.path.lexists(target):
        return jsonify(error="A file or folder with that name already exists."), 409
    try:
        os.mkdir(target)
    except OSError as error:
        return jsonify(error=f"Could not create folder: {error}"), 409
    root = next(item for item in list_fixed_drives() if item[:2].casefold() == drive.casefold())
    return jsonify(ok=True, name=name, path=drive_relative_path(root, target))


@app.route("/admin/audit")
@admin_required
def admin_audit():
    audit_buffer.flush(app)
    page = max(1, request.args.get("page", 1, type=int))
    query = AuditEvent.query.join(User, isouter=True)
    action = request.args.get("action", "")
    username = request.args.get("username", "").strip()
    path_filter = request.args.get("path", "").strip()
    if action in ("preview", "download", "delete", "delete_attempt", "delete_failed",
                  "rename", "rename_attempt", "rename_failed"):
        query = query.filter(AuditEvent.action == action)
    if username:
        query = query.filter(User.username.ilike(f"%{username}%"))
    if path_filter:
        query = query.filter(or_(AuditEvent.path.ilike(f"%{path_filter}%"),
                                 AuditEvent.new_path.ilike(f"%{path_filter}%")))
    pagination = query.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).paginate(page=page, per_page=50, error_out=False)
    return render_template("admin_audit.html", events=pagination.items, pagination=pagination,
                           filters={"action": action, "username": username, "path": path_filter})


@app.route("/api/drives")
@login_required
def api_drives():
    return jsonify(drives=[{"id": drive[:2], "label": drive[:2]} for drive in list_fixed_drives()])


@app.route("/api/browse")
@login_required
def browse_files():
    drive = request.args.get("drive", "")
    current = request.args.get("path", "")
    directory = resolve_drive_path(drive, current)
    if not os.path.isdir(directory):
        abort(400, description="path is not a folder")
    root = next(d for d in list_fixed_drives() if d[:2].casefold() == drive.casefold())
    favorite_paths = {
        favorite.path.casefold()
        for favorite in Favorite.query.filter_by(user_id=current_user.id, drive=drive[:2].upper()).all()
    }
    items = []
    try:
        with os.scandir(directory) as scan:
            entries = list(scan)
        def browse_sort(entry):
            try:
                is_directory = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_directory = False
            return (not is_directory, entry.name.casefold())
        entries.sort(key=browse_sort)
        for entry in entries:
            full_path = os.path.join(directory, entry.name)
            try:
                if _is_reparse_point(full_path):
                    continue
                rel = drive_relative_path(root, full_path)
                resolved = resolve_drive_path(drive, rel)
                entry_stat = entry.stat(follow_symlinks=False)
                if entry.is_dir(follow_symlinks=False):
                    try:
                        with os.scandir(resolved):
                            pass
                    except OSError:
                        continue
                    items.append({"name": entry.name, "path": rel, "type": "directory",
                                  "modified_at": int(entry_stat.st_mtime * 1000),
                                  "favorite": rel.casefold() in favorite_paths})
                elif entry.is_file(follow_symlinks=False):
                    ext = os.path.splitext(entry.name)[1].lower()
                    kind = "image" if ext in IMAGE_EXTENSIONS else "video" if ext in VIDEO_EXTENSIONS else "file"
                    row = {"name": entry.name, "path": rel, "type": kind,
                           "size": entry_stat.st_size,
                           "modified_at": int(entry_stat.st_mtime * 1000),
                           "favorite": rel.casefold() in favorite_paths}
                    if kind == "image":
                        row["thumbnail"] = url_for("thumbnail", drive=drive[:2], path=rel)
                    items.append(row)
            except (OSError, PermissionError, HTTPException):
                continue
    except OSError:
        abort(403, description="cannot read folder")
    return jsonify(drive=drive[:2].upper(), path=drive_relative_path(root, directory), items=items)


@app.route("/api/favorites", methods=["POST"])
@login_required
def update_favorite():
    body = request.get_json(silent=True) or {}
    drive = body.get("drive", "")
    relative_path = body.get("path", "")
    is_favorite = body.get("favorite")
    if not isinstance(is_favorite, bool) or not isinstance(relative_path, str) or not relative_path:
        abort(400, description="drive, file or folder path, and favorite state are required")

    normalized_drive = drive[:2].upper() if isinstance(drive, str) else ""
    if normalized_drive not in {d[:2].upper() for d in list_fixed_drives()}:
        abort(400, description="drive is not available")
    if is_favorite:
        resolved = resolve_drive_path(normalized_drive, relative_path)
        if not (os.path.isfile(resolved) or os.path.isdir(resolved)):
            abort(400, description="only files and folders can be favorited")
        root = next(d for d in list_fixed_drives() if d[:2].casefold() == normalized_drive.casefold())
        normalized_path = drive_relative_path(root, resolved).replace("\\", "/")
    else:
        # Permit removing stale favorites even after the source was moved/deleted.
        normalized_path = relative_path.replace("\\", "/").strip("/")
        if not normalized_path or any(part in (".", "..") for part in normalized_path.split("/")):
            abort(400, description="invalid favorite path")
    favorite = Favorite.query.filter_by(user_id=current_user.id, drive=normalized_drive,
                                        path=normalized_path).first()
    if is_favorite and favorite is None:
        db.session.add(Favorite(user_id=current_user.id, drive=normalized_drive,
                                path=normalized_path, item_type="directory" if os.path.isdir(resolved) else "file"))
        db.session.commit()
    elif not is_favorite and favorite is not None:
        db.session.delete(favorite)
        db.session.commit()
    return jsonify(ok=True, favorite=is_favorite, drive=normalized_drive, path=normalized_path)


@app.route("/api/delete", methods=["POST"])
@admin_required
def delete_file():
    body = request.get_json(silent=True) or {}
    drive, relative_path = body.get("drive", ""), body.get("path", "")
    path = resolve_drive_path(drive, relative_path)
    is_directory = os.path.isdir(path)
    if not os.path.isfile(path) and not is_directory:
        abort(400, description="path is not a file or folder")
    normalized_drive = drive[:2].upper()
    root = next(d for d in list_fixed_drives() if d[:2].casefold() == normalized_drive.casefold())
    if is_directory:
        _validate_recursive_delete(path, root)
    normalized_path = drive_relative_path(root, path).replace("\\", "/")

    # Persist the actor before removing the source file so a database error can
    # never silently turn a successful deletion into an unattributed one.
    event = AuditEvent(user_id=current_user.id, action="delete_attempt", drive=normalized_drive,
                       path=normalized_path, created_at=datetime.now(timezone.utc))
    db.session.add(event)
    db.session.commit()
    try:
        if is_directory:
            import shutil
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError:
        event.action = "delete_failed"
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("Could not persist failed file deletion status")
        kind = "folder" if is_directory else "file"
        return jsonify(error=f"The {kind} could not be deleted. It may be in use or access may be denied."), 409
    event.action = "delete"
    audit_recorded = True
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        audit_recorded = False
        app.logger.exception("Path was deleted but its audit status could not be finalized")
    return jsonify(ok=True, deleted=True, drive=normalized_drive, path=normalized_path,
                   deleted_type="folder" if is_directory else "file",
                   deleted_by=current_user.username, audit_recorded=audit_recorded)


@app.route("/api/rename", methods=["POST"])
@app.route("/api/rename-folder", methods=["POST"])
@login_required
def rename_folder():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(error="Send a JSON object with drive, path, and new_name."), 400
    drive, relative_path = body.get("drive", ""), body.get("path", "")
    try:
        new_name = validate_rename_name(body.get("new_name", ""))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    source = resolve_drive_path(drive, relative_path)
    is_directory = os.path.isdir(source)
    is_file = os.path.isfile(source)
    if not is_directory and not is_file:
        return jsonify(error="Only files and folders can be renamed."), 400
    root = next(item for item in list_fixed_drives() if item[:2].casefold() == drive.casefold())
    if os.path.normcase(os.path.realpath(source)) == os.path.normcase(os.path.realpath(root)):
        return jsonify(error="A drive root cannot be renamed."), 400
    if is_directory:
        configured_destination = os.path.realpath(get_save_dir())
        if _path_contains(source, configured_destination):
            return jsonify(error="The configured upload folder and its parent folders cannot be renamed."), 409
    parent = os.path.dirname(source)
    target = os.path.join(parent, new_name)
    kind = "folder" if is_directory else "file"
    if os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(target)):
        return jsonify(error=f"That is already the {kind}'s name."), 400
    if os.path.lexists(target):
        return jsonify(error="A file or folder with that name already exists."), 409
    normalized_drive = drive[:2].upper()
    old_path = drive_relative_path(root, source).replace("\\", "/")
    new_path = drive_relative_path(root, target).replace("\\", "/")
    event = AuditEvent(user_id=current_user.id, action="rename_attempt", drive=normalized_drive,
                       path=old_path, new_path=new_path, created_at=datetime.now(timezone.utc))
    db.session.add(event)
    db.session.commit()
    try:
        os.rename(source, target)
    except OSError as error:
        event.action = "rename_failed"
        db.session.commit()
        return jsonify(error=f"Could not rename {kind}: {error}"), 409

    try:
        old_prefix = old_path.casefold().rstrip("/")
        for favorite in Favorite.query.filter_by(drive=normalized_drive).all():
            saved_path = favorite.path.replace("\\", "/")
            folded = saved_path.casefold()
            matches = (folded == old_prefix or folded.startswith(old_prefix + "/")) if is_directory else folded == old_prefix
            if matches:
                updated_path = new_path + saved_path[len(old_path):]
                duplicate = Favorite.query.filter_by(user_id=favorite.user_id, drive=normalized_drive,
                                                     path=updated_path).first()
                if duplicate and duplicate.id != favorite.id:
                    db.session.delete(favorite)
                else:
                    favorite.path = updated_path
        event.action = "rename"
        db.session.commit()
    except Exception:
        db.session.rollback()
        audit_recorded = False
        try:
            os.rename(target, source)
            event.action = "rename_failed"
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception("Path rename completed but its database update could not be finalized")
        return jsonify(ok=True, renamed=True, drive=normalized_drive, old_path=old_path,
                       new_path=new_path, audit_recorded=audit_recorded,
                       renamed_type=kind,
                       warning="Path was renamed, but favorite or audit updates need attention."), 200
    return jsonify(ok=True, renamed=True, drive=normalized_drive, old_path=old_path,
                   new_path=new_path, renamed_type=kind, audit_recorded=True)


@app.route("/api/favorites")
@login_required
def list_favorites():
    favorites = Favorite.query.filter_by(user_id=current_user.id).order_by(Favorite.created_at.desc(), Favorite.id.desc()).all()
    roots = {drive[:2].upper(): drive for drive in list_fixed_drives()}
    items = []
    for favorite in favorites:
        drive = favorite.drive[:2].upper()
        relative_path = favorite.path.replace("\\", "/")
        name = relative_path.rsplit("/", 1)[-1] or drive
        item = {"drive": drive, "path": relative_path, "name": name,
                "type": favorite.item_type, "favorite": True, "available": False}
        root = roots.get(drive)
        if root:
            try:
                resolved = resolve_drive_path(drive, relative_path)
                if os.path.isfile(resolved):
                    ext = os.path.splitext(resolved)[1].lower()
                    item["type"] = "image" if ext in IMAGE_EXTENSIONS else "video" if ext in VIDEO_EXTENSIONS else "file"
                    item["size"] = os.path.getsize(resolved)
                    if item["type"] == "image":
                        item["thumbnail"] = url_for("thumbnail", drive=drive, path=relative_path)
                    item["available"] = True
                elif os.path.isdir(resolved):
                    item["type"] = "directory"
                    item["available"] = True
            except (HTTPException, OSError, StopIteration):
                pass
        items.append(item)
    return jsonify(items=items)


def _send_media(drive, relative_path, inline):
    path = resolve_drive_path(drive, relative_path)
    if not os.path.isfile(path):
        abort(400, description="path is not a file")
    ext = os.path.splitext(path)[1].lower()
    if ext not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
        abort(415, description="preview is not supported for this file type")
    mimetype = mimetypes.guess_type(path)[0]
    if ext == ".heic": mimetype = "image/heic"
    if ext == ".heif": mimetype = "image/heif"
    if ext == ".mov": mimetype = "video/quicktime"
    if ext == ".mkv": mimetype = "video/x-matroska"
    response = send_file(path, mimetype=mimetype, as_attachment=not inline, download_name=os.path.basename(path), conditional=True, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/api/thumbnail")
@login_required
def thumbnail():
    drive, relative_path = request.args.get("drive", ""), request.args.get("path", "")
    path = resolve_drive_path(drive, relative_path)
    if os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS:
        abort(415)
    stat = os.stat(path)
    cache_key = hashlib.sha256(f"{os.path.normcase(path)}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")).hexdigest()
    thumb_path = os.path.join(thumbnail_dir, cache_key + ".jpg")
    if not os.path.exists(thumb_path):
        try:
            with Image.open(path) as image:
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((256, 256), Image.Resampling.LANCZOS)
                image.save(thumb_path, "JPEG", quality=82, optimize=True)
        except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
            abort(415, description="image could not be previewed")
    try:
        os.utime(thumb_path, None)
    except OSError:
        pass
    return send_file(thumb_path, mimetype="image/jpeg", max_age=3600)


def _image_preview_file(path, max_dimension=2048, quality=82):
    """Return a cached browser-friendly rendition without altering downloads."""
    stat = os.stat(path)
    rendition = "full" if max_dimension is None else str(max_dimension)
    cache_key = hashlib.sha256(
        f"preview:{os.path.normcase(path)}:{stat.st_size}:{stat.st_mtime_ns}:{rendition}:{quality}".encode("utf-8")
    ).hexdigest()
    try:
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source)
            if max_dimension is not None:
                image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            has_alpha = image.mode in ("RGBA", "LA") or "transparency" in image.info
            suffix = ".png" if has_alpha else ".jpg"
            cached_path = os.path.join(thumbnail_dir, cache_key + suffix)
            if not os.path.exists(cached_path):
                temp_path = cached_path + "." + uuid.uuid4().hex + ".tmp"
                if has_alpha:
                    image.convert("RGBA").save(temp_path, "PNG", optimize=True)
                else:
                    image.convert("RGB").save(temp_path, "JPEG", quality=quality, optimize=True)
                try:
                    os.replace(temp_path, cached_path)
                finally:
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
            return cached_path, "image/png" if has_alpha else "image/jpeg"
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
        abort(415, description="image could not be previewed")


@app.route("/api/image-preview")
@login_required
def optimized_image_preview():
    path = resolve_drive_path(request.args.get("drive", ""), request.args.get("path", ""))
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS:
        abort(415, description="image preview is not supported")
    cached_path, mimetype = _image_preview_file(path)
    try:
        os.utime(cached_path, None)
    except OSError:
        pass
    response = send_file(cached_path, mimetype=mimetype, max_age=3600, conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.route("/api/image-preview/source")
@login_required
def full_resolution_image_preview():
    """Serve a browser-compatible full-resolution preview only when zoom is used."""
    path = resolve_drive_path(request.args.get("drive", ""), request.args.get("path", ""))
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS:
        abort(415, description="image preview is not supported")
    cached_path, mimetype = _image_preview_file(path, max_dimension=None, quality=95)
    try:
        os.utime(cached_path, None)
    except OSError:
        pass
    response = send_file(cached_path, mimetype=mimetype, max_age=3600, conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.route("/api/preview")
@login_required
def preview_media():
    return _send_media(request.args.get("drive", ""), request.args.get("path", ""), inline=True)


@app.route("/api/audit/preview", methods=["POST"])
@login_required
def audit_preview():
    body = request.get_json(silent=True) or {}
    drive, relative_path = body.get("drive", ""), body.get("path", "")
    path = resolve_drive_path(drive, relative_path)
    if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
        abort(415)
    _queue_audit("preview", drive, relative_path)
    endpoint = "optimized_image_preview" if os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS else "preview_media"
    return jsonify(ok=True, url=url_for(endpoint, drive=drive[:2], path=relative_path))


@app.route("/api/download/ticket", methods=["POST"])
@login_required
def create_file_ticket():
    body = request.get_json(silent=True) or {}
    drive, relative_path = body.get("drive", ""), body.get("path", "")
    path = resolve_drive_path(drive, relative_path)
    if not os.path.isfile(path):
        abort(400, description="path is not a file")
    token = _ticket(current_user.id, "file", drive[:2].upper(), relative_path, os.path.basename(path))
    _queue_audit("download", drive, relative_path)
    return jsonify(url=url_for("download_ticket", token=token), name=os.path.basename(path))


@app.route("/api/download/ticket/<token>")
@login_required
def download_ticket(token):
    with download_ticket_lock:
        ticket = download_tickets.get(token)
    if not ticket or ticket["expires"] < time.time() or ticket["user_id"] != current_user.id:
        abort(404)
    if ticket["kind"] == "archive":
        path = ticket["path"]
        if not os.path.isfile(path): abort(404)
        file_response = send_file(path, mimetype="application/zip", as_attachment=True,
                                  download_name=ticket["filename"], conditional=False, max_age=0)
        headers = dict(file_response.headers)
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Cache-Control"] = "private, no-store"
        def stream_and_remove():
            try:
                yield from file_response.response
            finally:
                file_response.close()
                try: os.remove(path)
                except OSError: pass
        return Response(stream_with_context(stream_and_remove()), headers=headers)
    if ticket["kind"] != "file": abort(404)
    path = resolve_drive_path(ticket["drive"], ticket["path"])
    if not os.path.isfile(path): abort(404)
    response = send_file(path, as_attachment=True, download_name=ticket["filename"], conditional=True, max_age=0)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


def collect_drive_archive_entries(drive, base_path, selected_paths):
    base_real = os.path.realpath(base_path)
    root = next(d for d in list_fixed_drives() if d[:2].casefold() == drive.casefold())
    found = {}
    def add_file(source):
        arc = os.path.relpath(source, base_real).replace(os.sep, "/")
        found.setdefault(arc, (source, arc, False, os.path.getsize(source)))
    def walk(directory):
        try:
            children = sorted(os.scandir(directory), key=lambda child: child.name.casefold())
        except OSError:
            abort(403, description="cannot read selected folder")
        for child in children:
            child_path = os.path.join(directory, child.name)
            try:
                if _is_reparse_point(child_path): continue
                rel = drive_relative_path(root, child_path)
                resolve_drive_path(drive, rel)
                arc = os.path.relpath(child_path, base_real).replace(os.sep, "/")
                if child.is_dir(follow_symlinks=False):
                    found.setdefault(arc + "/", (child_path, arc + "/", True, 0))
                    walk(child_path)
                elif child.is_file(follow_symlinks=False):
                    add_file(child_path)
            except (OSError, HTTPException):
                continue
    for selected in selected_paths:
        source = resolve_drive_path(drive, selected)
        try:
            inside = os.path.normcase(os.path.commonpath([base_real, source])) == os.path.normcase(base_real)
        except ValueError:
            inside = False
        if not inside or source == base_real: abort(403, description="selection is outside the current folder")
        if os.path.isdir(source):
            arc = os.path.relpath(source, base_real).replace(os.sep, "/")
            found.setdefault(arc + "/", (source, arc + "/", True, 0))
            walk(source)
        elif os.path.isfile(source): add_file(source)
        else: abort(400, description="selected item is not a file or folder")
    entries = list(found.values())
    if not entries: abort(400, description="selection contains no downloadable files")
    if len(entries) > MAX_ZIP_FILES or sum(entry[3] for entry in entries) > MAX_ZIP_BYTES:
        abort(413, description="selection exceeds ZIP limits")
    return entries


@app.route("/api/download/archive", methods=["POST"])
@login_required
def create_download_archive():
    body = request.get_json(silent=True) or {}
    drive, base, selected = body.get("drive", ""), body.get("base", ""), body.get("paths")
    if not isinstance(selected, list) or not selected or len(selected) > MAX_ZIP_FILES or any(not isinstance(item, str) for item in selected):
        abort(400, description="select one or more files or folders")
    base_path = resolve_drive_path(drive, base)
    if not os.path.isdir(base_path): abort(400, description="base path is not a folder")
    entries = collect_drive_archive_entries(drive, base_path, selected)
    token = secrets.token_urlsafe(32)
    archive_name = f"sbm-download-{uuid.uuid4().hex}.zip"
    os.makedirs(OUTGOING_DIR, exist_ok=True)
    temp_path = os.path.join(OUTGOING_DIR, archive_name + ".tmp")
    archive_path = os.path.join(OUTGOING_DIR, archive_name)
    try:
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for source, archive_entry, is_dir, _size in entries:
                if is_dir: archive.writestr(archive_entry, "")
                else: archive.write(source, archive_entry)
        os.replace(temp_path, archive_path)
    except Exception:
        for path in (temp_path, archive_path):
            try: os.remove(path)
            except OSError: pass
        raise
    for source, _entry, is_dir, _size in entries:
        if not is_dir:
            _queue_audit("download", drive, drive_relative_path(next(d for d in list_fixed_drives() if d[:2].casefold() == drive.casefold()), source))
    with download_ticket_lock:
        download_tickets[token] = {"user_id": current_user.id, "kind": "archive", "drive": drive[:2].upper(),
                                   "path": archive_path, "filename": f"SBM-files-{token[:8]}.zip", "expires": time.time() + 3600}
    return jsonify(url=url_for("download_ticket", token=token), name=f"SBM-files-{token[:8]}.zip")


@app.route("/init", methods=["POST"])
@csrf.exempt
def init():
    data = request.get_json(force=True)
    upload_id = data.get("id", "")
    if not ID_RE.match(upload_id):
        return jsonify(error="bad id"), 400

    # Already uploaded and still present on the laptop -> tell the browser to skip it.
    if data.get("force"):
        clear_done(upload_id)
    else:
        saved, saved_root = _done_record(read_done().get(upload_id))
        if saved and saved_root and os.path.exists(os.path.join(saved_root, *saved.split("/"))):
            return jsonify(done=True, saved=saved)
        if saved and not saved_root and os.path.exists(os.path.join(get_save_dir(), *saved.split("/"))):
            return jsonify(done=True, saved=saved)

    total = int(data["total"])
    size = int(data["size"])
    d = upload_dir(upload_id)

    # Chunk size changed since the partial upload started -> old chunks no longer line up.
    meta = load_meta(upload_id)
    if meta and meta["total"] != total:
        shutil.rmtree(d, ignore_errors=True)
        meta = None

    os.makedirs(d, exist_ok=True)
    if meta is None:
        meta = {"parts": safe_parts(data.get("name", "")), "size": size, "total": total,
                "destination": get_save_dir()}
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
    elif not meta.get("destination"):
        # A pre-upgrade resumable upload has no destination snapshot. Bind it to
        # the current setting once, then keep that choice stable from here on.
        meta["destination"] = get_save_dir()
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
    return jsonify(received=received_chunks(upload_id, meta["total"]))


@app.route("/chunk", methods=["POST"])
@csrf.exempt
def chunk():
    upload_id = request.args.get("id", "")
    meta = load_meta(upload_id)
    if meta is None:
        return jsonify(error="unknown upload"), 404
    try:
        index = int(request.args.get("index", "-1"))
    except ValueError:
        return jsonify(error="bad index"), 400
    if not 0 <= index < meta["total"]:
        return jsonify(error="index out of range"), 400

    d = upload_dir(upload_id)
    tmp_path = os.path.join(d, f"part_{index}.{uuid.uuid4().hex[:6]}.tmp")
    with open(tmp_path, "wb") as f:
        shutil.copyfileobj(request.stream, f, length=1024 * 1024)
    os.replace(tmp_path, os.path.join(d, f"part_{index}"))  # atomic: a part is complete or absent
    return jsonify(ok=True)


@app.route("/complete", methods=["POST"])
@csrf.exempt
def complete():
    body = request.get_json(force=True) or {}
    upload_id = body.get("id", "")
    want_extract = bool(body.get("extract", False))
    delete_zip = bool(body.get("delete_zip", False))

    if not ID_RE.match(upload_id or ""):
        return jsonify(error="unknown upload"), 404
    completion_lock = complete_locks[int(upload_id[:2], 16) % len(complete_locks)]
    with completion_lock:
        meta = load_meta(upload_id)
        if meta is None:
            # Might be a repeated call after a successful assemble.
            saved, _saved_root = _done_record(read_done().get(upload_id))
            if saved:
                return jsonify(saved=saved)
            return jsonify(error="unknown upload"), 404

        d = upload_dir(upload_id)
        missing = [i for i in range(meta["total"]) if not os.path.exists(os.path.join(d, f"part_{i}"))]
        if missing:
            return jsonify(error="missing chunks", missing=missing), 409

        parts = meta["parts"]
        assembly_started = time.perf_counter()
        assembled = os.path.join(d, "assembled.tmp")
        with open(assembled, "wb") as out:
            for i in range(meta["total"]):
                with open(os.path.join(d, f"part_{i}"), "rb") as part:
                    shutil.copyfileobj(part, out, length=4 * 1024 * 1024)
        written = os.path.getsize(assembled)
        if written != meta["size"]:
            os.remove(assembled)
            return jsonify(error="size mismatch", expected=meta["size"], got=written), 422

        assembly_seconds = time.perf_counter() - assembly_started

        # An upload keeps the destination it captured at /init, even if an
        # administrator changes the default while chunks are arriving.
        destination = os.path.abspath(meta.get("destination") or get_save_dir())
        try:
            os.makedirs(destination, exist_ok=True)
        except OSError as e:
            return jsonify(error=f"cannot create destination folder: {e}"), 409
        dest_dir = os.path.join(destination, *parts[:-1])
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as e:
            return jsonify(error=f"cannot create folder: {e}"), 409

        # Keep the lock around only name selection and the atomic rename. Large
        # chunk reads/writes above can now run at the same time for other uploads.
        with destination_lock:
            name, final = unique_path(dest_dir, parts[-1])
            os.replace(assembled, final)

        saved_rel = "/".join(parts[:-1] + [name])
        result = {"saved": saved_rel}
        done_rel = saved_rel
        result["timings"] = {"assembly_seconds": round(assembly_seconds, 4)}

        # Optional: unpack zips (iOS "Compress" output) into a real folder.
        if want_extract and name.lower().endswith(".zip") and zipfile.is_zipfile(final):
            extraction_started = time.perf_counter()
            try:
                root, count = extract_zip(final, dest_dir, name[:-4])
                done_rel = "/".join(parts[:-1] + [root])
                result["extracted"] = {"files": count, "root": done_rel}
                if delete_zip:
                    os.remove(final)
            except Exception as e:  # keep the zip so nothing is lost
                result["extract_error"] = str(e)
            finally:
                result["timings"]["extraction_seconds"] = round(time.perf_counter() - extraction_started, 4)

        mark_done(upload_id, done_rel, destination)
        shutil.rmtree(d, ignore_errors=True)
        return jsonify(result)


if __name__ == "__main__":
    with app.app_context():
        migrate_upgrade(directory=os.path.join(os.path.dirname(__file__), "migrations"))
        ensure_app_settings()
        ensure_setup_token()
    start_audit_flush_worker(app, interval_seconds=300)
    start_thumbnail_cleanup_worker()
    start_remote_control_cleanup_worker()
    from clipboard_bridge import start_clipboard_bridge
    clipboard_bridge_server, _clipboard_bridge_thread = start_clipboard_bridge()
    print(f"Clipboard Shortcut bridge: http://127.0.0.1:{clipboard_bridge_server.server_port}/api/clipboard")
    addresses = sorted({item[4][0] for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                        if not item[4][0].startswith(("127.", "169.254."))})
    if addresses:
        for ip in addresses:
            print(f"Open on iPhone: http://{ip}:8000")
    else:
        print("Open on this laptop: http://127.0.0.1:8000")
    app.run(host="0.0.0.0", port=int(os.getenv("SBM_PORT", "8000")), threaded=True)

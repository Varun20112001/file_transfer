"""Loopback ngrok bridge for keyed clipboard access and scoped public shares."""

import os
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, abort, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.serving import make_server

import sbm
from database import db


bridge_app = Flask(
    "sbm_clipboard_bridge",
    template_folder=str(Path(__file__).resolve().parent / "templates"),
    static_folder=None,
)
# Flask-SQLAlchemy resolves sqlite:/// URLs relative to each Flask app's
# instance directory. The bridge must share SBM's configured instance path so
# it reads the same user database and share records.
bridge_app.instance_path = sbm.app.instance_path
bridge_app.config.update(sbm.app.config)
db.init_app(bridge_app)

share_rate_lock = threading.Lock()
share_rate_events = {}


def _check_share_rate_limit():
    now = time.time()
    address = request.remote_addr or "unknown"
    with share_rate_lock:
        events = [stamp for stamp in share_rate_events.get(address, ()) if now - stamp < 60]
        if len(events) >= 600:
            share_rate_events[address] = events
            abort(429, description="Too many share requests. Please wait and try again.")
        events.append(now)
        share_rate_events[address] = events
        for old in [key for key, stamps in share_rate_events.items()
                    if not stamps or now - stamps[-1] >= 600]:
            share_rate_events.pop(old, None)


def _authorized_share():
    _check_share_rate_limit()
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer":
        abort(401, description="A share link is required.")
    return sbm.authenticate_public_share(token, request.headers.get("X-SBM-Share-Passcode", ""))


@bridge_app.after_request
def add_share_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.path == "/share" or request.path.startswith("/api/public-share/"):
        response.headers["Cache-Control"] = "no-store"
    if request.path == "/share":
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; "
            "style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
    return response


@bridge_app.errorhandler(HTTPException)
def share_http_error(error):
    if request.path.startswith("/api/public-share/"):
        message = "passcode_required" if error.description == "passcode_required" else str(error.description)
        return jsonify(error=message), error.code
    return error


@bridge_app.errorhandler(Exception)
def share_internal_error(error):
    bridge_app.logger.exception("Unhandled bridge error on %s", request.path)
    if request.path.startswith("/api/"):
        return jsonify(error="The share service encountered an internal error. Check the SBM log for details."), 500
    return "The share page could not be loaded. Check the SBM log for details.", 500


@bridge_app.post("/api/clipboard")
def receive_clipboard_text():
    # No UI, upload routes, file browsing, or session endpoints are registered
    # on this app. ngrok should target this listener, never SBM's main port.
    return sbm._process_clipboard_request(require_local=False)


@bridge_app.post("/api/clipboard/image")
def receive_clipboard_image():
    return sbm._process_clipboard_image_request(require_local=False)


@bridge_app.get("/share")
def public_share_page():
    return render_template("public_share.html")


@bridge_app.get("/api/public-share/items")
def public_share_items():
    share = _authorized_share()
    entry_id = request.args.get("entry_id")
    subpath = request.args.get("subpath", "")
    items, folder_name = sbm.list_public_share_items(share, entry_id, subpath)
    path = subpath
    if entry_id is None:
        path = ""
        sbm._record_share_access(share, "view")
    else:
        entry = sbm._share_entry_or_404(share, entry_id)
        relative = "/".join(part for part in (entry.path, subpath) if part)
        sbm._record_share_access(share, "view", entry, relative)
    return jsonify(items=items, folder_name=folder_name, entry_id=entry_id,
                   subpath=path, expires_at=share.expires_at.isoformat())


@bridge_app.get("/api/public-share/thumbnail")
def public_share_thumbnail():
    share = _authorized_share()
    entry_id = request.args.get("entry_id")
    subpath = request.args.get("subpath", "")
    return sbm.public_share_thumbnail_response(share, entry_id, subpath)


@bridge_app.post("/api/public-share/tickets")
def create_public_share_ticket():
    share = _authorized_share()
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    token = sbm.create_public_share_ticket(
        share, action, entry_id=body.get("entry_id"), subpath=body.get("subpath", ""),
        selections=body.get("items"), base_entry_id=body.get("base_entry_id"),
        base_subpath=body.get("base_subpath", ""),
    )
    return jsonify(url=f"/api/public-share/tickets/{token}")


@bridge_app.get("/api/public-share/tickets/<token>")
def download_public_share_ticket(token):
    return sbm.public_share_ticket_response(token)


def start_clipboard_bridge():
    host = os.getenv("SBM_CLIPBOARD_BRIDGE_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise RuntimeError("The clipboard bridge must bind to loopback only.")
    port = int(os.getenv("SBM_CLIPBOARD_BRIDGE_PORT", "8765"))
    server = make_server(host, port, bridge_app, threaded=True)
    import threading

    thread = threading.Thread(target=server.serve_forever,
                              name="sbm-clipboard-bridge", daemon=True)
    thread.start()
    return server, thread


